# app/api/routes.py
"""
API routes for MSP Assistant.

Handles chat, workflow, and user endpoints with an async fire-and-poll pattern
for long-running operations:
  1. POST /chat  — enqueues work in a background asyncio Task, returns request_id.
  2. GET  /chat/{id}     — client polls DynamoDB for the finished result.
  3. GET  /chat/{id}/stream — SSE stream that forwards progress events from DynamoDB
                              as the background Task writes them (see chat_state.py).

Workflow endpoints (/workflows/*) follow the same async pattern:
  step approval → background Task → DynamoDB → poll or SSE.

Auth endpoints (/auth/*) store Cognito refresh tokens in httpOnly cookies so
the frontend never has to touch localStorage for long-lived credentials.

Architecture note:
  All agent work runs in AgentCore Runtime (serverless).  This file is the
  HTTP surface only — no agent logic lives here.
"""

from fastapi import APIRouter, Depends, HTTPException, status, Cookie, Response, Request, Query, UploadFile, File, Form
from fastapi.responses import StreamingResponse, JSONResponse, FileResponse
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, validator
from app.core.auth import get_current_user
from app.services.account_service import get_account_service
from app.core.secrets_credential_manager import get_current_msp_principal_arn, get_current_msp_account_id
from app.services.health_service import get_health_service
from app.services.security_inventory_service import get_security_inventory_service
from app.services.workflow_service import get_workflow_service
from app.core.direct_router import get_direct_router
from app.core.config import settings
import asyncio
import threading
import uuid
import re
import logging
import os

logger = logging.getLogger(__name__)

router = APIRouter()


def _safe_error_message(exc: Exception) -> str:
    """Return a generic error message safe to surface to users.
    Full exception details are already logged at the call site before fail_request.
    """
    from botocore.exceptions import ClientError
    if isinstance(exc, ClientError):
        return f"AWS service error ({exc.response['Error']['Code']}). Check server logs for details."
    return "An unexpected error occurred. Please try again."


def _raise_cost_api_error(action: str, exc: Exception) -> None:
    logger.error("Failed to %s: %s", action, exc, exc_info=True)
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"{action.capitalize()} is temporarily unavailable. Please try again shortly.",
    )


def _raise_billing_api_error(action: str, exc: Exception) -> None:
    logger.error("Failed to %s: %s", action, exc, exc_info=True)
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"{action.capitalize()} is temporarily unavailable. Please try again shortly.",
    )


async def _await_service_with_timeout(action: str, coro, timeout_seconds: int = 20):
    try:
        return await asyncio.wait_for(coro, timeout=timeout_seconds)
    except asyncio.TimeoutError as exc:
        logger.error("%s timed out after %ss", action, timeout_seconds, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"{action.capitalize()} is temporarily unavailable because the request timed out. Please try again shortly.",
        ) from exc


def _apply_cost_request_account_context(account_name: Optional[str], payer_scope_only: bool = False) -> None:
    """Scope cost queries to the selected sidebar account for this request.

    Cost Explorer billing APIs are queried from the MSP/payer side and then
    narrowed with LINKED_ACCOUNT. For selected customer accounts we still load
    the account reference/session metadata so the cost service can resolve the
    exact configured AWS account ID for that LINKED_ACCOUNT filter.
    """
    from app.core.workspace_context import get_workspace_context

    if account_name is None:
        return
    normalized_account_name = _sanitize_account_name((account_name or "default").strip()) or "default"
    workspace = get_workspace_context()
    if normalized_account_name == "default":
        workspace.set_account_reference(None)
        return
    if payer_scope_only:
        workspace.set_account_reference(normalized_account_name)
        return
    if not workspace.set_current_account(normalized_account_name):
        workspace.set_account_reference(normalized_account_name)


def _clear_billing_request_account_context() -> None:
    """Force billing automation APIs to use the MSP consolidated payer scope."""
    from app.core.workspace_context import get_workspace_context

    get_workspace_context().clear_context()

# AgentCore Memory client — shared across requests, lazy-initialized
_memory_client = None
_memory_client_lock = threading.Lock()

def _user_session_id(user_id: str, account_name: str = "default") -> str:
    """Daily-rotating AgentCore Memory session ID scoped to the selected account."""
    from datetime import date
    safe_account = _sanitize_account_name(account_name or "default") or "default"
    return f"msp-{user_id}-{safe_account}-{date.today().isoformat()}"


def _get_memory_client():
    """Lazy-init AgentCore MemoryClient; returns None if MEMORY_ID not set."""
    global _memory_client
    if _memory_client is not None:
        return _memory_client
    memory_id = settings.MEMORY_ID
    if not memory_id:
        return None
    with _memory_client_lock:
        if _memory_client is not None:
            return _memory_client
        try:
            from bedrock_agentcore.memory import MemoryClient
            _memory_client = MemoryClient(region_name=settings.AWS_REGION)
            logger.info("AgentCore MemoryClient initialized for direct routing path")
        except Exception as e:
            logger.warning(f"AgentCore MemoryClient init failed: {e}")
    return _memory_client


# Cached SemanticFacts strategy ID — resolved once, reused across requests
_semantic_strategy_id = None
_semantic_strategy_id_lock = threading.Lock()


def _get_semantic_strategy_id() -> str:
    """Lazy-resolve the SemanticFacts memory strategy ID; returns '' if unavailable."""
    global _semantic_strategy_id
    if _semantic_strategy_id is not None:
        return _semantic_strategy_id
    memory_id = settings.MEMORY_ID
    if not memory_id:
        return ""
    with _semantic_strategy_id_lock:
        if _semantic_strategy_id is not None:
            return _semantic_strategy_id
        try:
            mem_client = _get_memory_client()
            if mem_client:
                strategies = mem_client.get_memory_strategies(memory_id)
                for s in strategies:
                    if s.get("name") == "SemanticFacts":
                        _semantic_strategy_id = s.get("strategyId", s.get("memoryStrategyId", ""))
                        if _semantic_strategy_id:
                            logger.info(f"SemanticFacts strategy ID resolved: {_semantic_strategy_id}")
                        break
        except Exception as e:
            logger.warning(f"Failed to resolve SemanticFacts strategy ID: {e}")
    return _semantic_strategy_id or ""


def _truncate_for_context(content: str, role: str) -> str:
    """Truncate a conversation turn for context — longer budget for assistant responses."""
    max_len = 200 if role.upper() == "USER" else 800
    if len(content) <= max_len:
        return content
    truncated = content[:max_len]
    last_period = truncated.rfind('. ')
    if last_period > max_len * 0.6:
        truncated = truncated[:last_period + 1]
    return truncated + " ... [truncated]"


# Shared regex for sanitizing account names — single source of truth for validator and helper
_ACCOUNT_NAME_UNSAFE_CHARS = r'[^a-z0-9_]'

# UUID format: 8-4-4-4-12 hex digits
_CONVERSATION_ID_PATTERN = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


# Request/Response Models
class ChatRequest(BaseModel):
    message: str
    account_name: Optional[str] = "default"
    workflow_enabled: bool = False
    full_automation: bool = False
    conversation_id: Optional[str] = None

    @validator('account_name')
    @classmethod
    def sanitize_account_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        # Strip chars that could break the metadata JSON prefix injected into A2A prompts
        sanitized = re.sub(_ACCOUNT_NAME_UNSAFE_CHARS, '', v)
        if sanitized != v:
            logger.warning(f"account_name sanitized: {v!r} -> {sanitized!r}")
        return sanitized

    @validator('conversation_id')
    @classmethod
    def validate_conversation_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip().lower()
        if not _CONVERSATION_ID_PATTERN.match(v):
            raise ValueError("conversation_id must be a valid UUID")
        return v


def _sanitize_account_name(name: str) -> str:
    """Sanitize path-param account names (same rule as ChatRequest validator)."""
    return re.sub(_ACCOUNT_NAME_UNSAFE_CHARS, '', name)


class ChatResponse(BaseModel):
    success: bool
    content: str
    agent_type: str
    workflow_triggered: bool = False
    workflow_id: Optional[str] = None


class AccountCreateRequest(BaseModel):
    account_name: str
    account_id: str
    description: Optional[str] = None


class AccountRenameRequest(BaseModel):
    display_name: str


class AccountResponse(BaseModel):
    id: str
    name: str
    account_id: str
    status: str
    role_name: str
    external_id: str
    created_at: Optional[str]
    needs_refresh: bool


class CostReportRequest(BaseModel):
    report_name: str
    report_type: str
    output_format: str
    filters: Dict[str, Any] = {}
    schedule: Dict[str, Any] = {}
    delivery: Dict[str, Any] = {}


class BillingReportRequest(BaseModel):
    report_name: str
    output_format: str = "xlsx"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    accounts: List[str] = []
    services: List[str] = []
    schedule: Dict[str, Any] = {}
    delivery: Dict[str, Any] = {}


class BillingScheduleUpdateRequest(BaseModel):
    daily_sync_cron: Optional[str] = None
    midmonth_consolidation_cron: Optional[str] = None
    month_end_consolidation_cron: Optional[str] = None
    report_generation_cron: Optional[str] = None


class AdminUserCreateRequest(BaseModel):
    name: str
    email: str
    role: str


class AdminUserUpdateRequest(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    role: Optional[str] = None
    status: Optional[str] = None


class AdminWebhookConfigRequest(BaseModel):
    teams: Optional[Dict[str, Any]] = None
    slack: Optional[Dict[str, Any]] = None
    custom: Optional[List[Dict[str, Any]]] = None


class AdminSettingsUpdateRequest(BaseModel):
    alert_email: Optional[str] = None
    report_frequency: Optional[str] = None
    enable_24_7_monitoring: Optional[bool] = None
    send_cost_anomaly_notifications: Optional[bool] = None
    auto_remediation_idle_resources: Optional[bool] = None
    dark_mode: Optional[str] = None
    timezone: Optional[str] = None
    currency: Optional[str] = None


class InfracostEstimateRequest(BaseModel):
    iac_content: str
    provider: str = "terraform"


class InfracostCompareRequest(BaseModel):
    current_iac: str
    proposed_iac: str
    provider: str = "terraform"


class InfracostSimulationRequest(BaseModel):
    service: Optional[str] = None
    scale_multiplier: float = 1.0
    rds_multi_az: bool = False
    traffic_growth_multiplier: float = 1.0


class InfracostUploadSessionRequest(BaseModel):
    filename: str
    template_filename: Optional[str] = None
    assumptions: Dict[str, Any] = {}
    project_content_type: Optional[str] = None
    template_content_type: Optional[str] = None


class InfracostS3AnalysisRequest(BaseModel):
    s3_url: str
    assumptions: Dict[str, Any] = {}
    template_s3_url: Optional[str] = None


class AlertRuleRequest(BaseModel):
    name: str
    type: str
    threshold: Optional[float] = None
    severity: Optional[str] = "medium"
    channels: List[str] = []
    enabled: bool = True


class NotificationTestRequest(BaseModel):
    channel: str
    title: Optional[str] = None
    message: Optional[str] = None
    webhook_url: Optional[str] = None
    channel_name: Optional[str] = None
    email: Optional[str] = None


class MonitoringConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    selected_accounts: Optional[List[str]] = None
    suppression_minutes: Optional[int] = None
    auto_resolve_after_minutes: Optional[int] = None
    teams: Optional[Dict[str, Any]] = None
    categories: Optional[Dict[str, Any]] = None


class MonitoringRunRequest(BaseModel):
    accounts: Optional[List[str]] = None


# Helper Functions
# Keyword sets per domain — single source of truth for both routing functions
_AGENT_KEYWORDS = {
    'cost':       ['cost', 'spend', 'bill', 'budget', 'pricing', 'expense', 'saving'],
    'cloudwatch': ['alarm', 'cloudwatch', 'metric', 'log', 'monitor', 'cw', 'performance', 'cpu', 'memory', 'utilization'],
    'security':   ['security', 'finding', 'compliance', 'vulnerability', 'securityhub', 'risk'],
    'advisor':    ['advisor', 'best practice', 'recommendation', 'trusted', 'optimize', 'optimization', 'health check', 'health'],
    'youtrack':   ['youtrack', 'ticket', 'issue', 'incident', 'task', 'bug'],
    'knowledge':  ['knowledge', 'troubleshoot', 'how to', 'guide', 'kb', 'fix', 'resolve'],
}
_COMPREHENSIVE_KEYWORDS = ['health check', 'complete', 'full', 'overview', 'summary', 'all', 'everything', 'environment', 'status']


def _detect_agent_stage(message: str) -> str:
    """Return the single best-match agent domain, or 'supervisor' for ambiguous queries."""
    return _detect_multi_agents(message)[0]


def _detect_multi_agents(message: str) -> list:
    """Return ordered list of agent domains needed to answer this query."""
    msg = message.lower()
    matches = {agent: any(w in msg for w in words) for agent, words in _AGENT_KEYWORDS.items()}
    is_comprehensive = any(w in msg for w in _COMPREHENSIVE_KEYWORDS)

    agents = []
    if is_comprehensive:
        if matches['cost'] or 'spending' in msg:
            agents.append('cost')
        agents.extend(['cloudwatch', 'security', 'advisor'])
    else:
        for agent in _AGENT_KEYWORDS:
            if matches[agent]:
                agents.append(agent)

    # Deduplicate while preserving order
    seen: set = set()
    unique = []
    for a in agents:
        if a not in seen:
            seen.add(a)
            unique.append(a)
    return unique if unique else ['supervisor']


def _detect_alarm_in_response(response_text: str) -> bool:
    """
    Regex-based heuristic that decides whether an agent response contains active alarms.

    First checks an explicit no-alarm phrase list to avoid false positives (e.g. a
    response that says "found 0 active alarms" would otherwise match the count regex).
    Then tries count-based patterns ("3 active alarms"), and finally scans for alarm
    state indicators such as emoji markers or status strings.

    Args:
        response_text: Raw text returned by a CloudWatch or other agent.

    Returns:
        True if the response appears to describe at least one active alarm.
    """
    text = response_text.lower()
    no_alarm_phrases = [
        "no active alarms", "0 active alarms", "no alarms",
        "found 0 active alarms", "not see any", "don't see any",
        "active alarms: 0", "zero alarms", "no active alarm"
    ]
    if any(phrase in text for phrase in no_alarm_phrases):
        return False
    # Regex patterns that extract the count of alarms from common agent phrasing.
    # If every matched count is 0 we return False; any count > 0 returns True.
    count_patterns = [
        r'(\d+)\s+active\s+alarms?',
        r'found\s+(\d+)\s+alarms?',
        r'(\d+)\s+alarms?\s+detected',
        r'(\d+)\s+alarms?\s+found',
    ]
    for pattern in count_patterns:
        count_matches = re.findall(pattern, text)
        if count_matches:
            for count in count_matches:
                if int(count) > 0:
                    return True
            return False
    alarm_indicators = [
        "alarm state", "status: alarm", "state: alarm",
        "🚨", "⚠️", "in alarm state",
        "currently have 1", "currently have 2",
        "[critical]", "active alarm", "critical alarm",
    ]
    return any(indicator in text for indicator in alarm_indicators)


async def _detect_remediation_intent_llm(response_text: str) -> bool:
    """
    Use Supervisor Runtime to classify whether a response contains
    actionable issues requiring remediation (alarms, security findings, cost anomalies).

    Falls back to regex on any failure.
    """
    try:
        SUPERVISOR_RUNTIME_ARN = os.getenv("SUPERVISOR_RUNTIME_ARN")
        AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
        if not SUPERVISOR_RUNTIME_ARN:
            return _detect_alarm_in_response(response_text)

        from app.core.agentcore_client import get_agentcore_client
        agentcore = get_agentcore_client(region=AWS_REGION)

        classification_prompt = f"""Classify this AWS agent response. Does it contain an actionable issue that needs remediation?

Response text (first 1500 chars):
{response_text[:1500]}

Actionable issues include:
- CloudWatch alarms in ALARM state
- Security Hub findings with CRITICAL or HIGH severity
- Cost anomalies or budget threshold breaches
- Trusted Advisor warnings requiring action

Reply with ONLY one word: YES or NO"""

        result = await agentcore.invoke_runtime(
            runtime_arn=SUPERVISOR_RUNTIME_ARN,
            payload={
                "prompt": classification_prompt,
                "session_id": f"intent-classify-{uuid.uuid4().hex[:8]}"
            }
        )
        answer = result.get("response", "").strip().upper()
        return answer.startswith("YES")
    except Exception as e:
        logger.warning(f"LLM intent classification failed, falling back to regex: {e}")
        return _detect_alarm_in_response(response_text)


async def _should_trigger_remediation(response_text: str) -> bool:
    """
    Router: checks REMEDIATION_DETECTION_MODE config and delegates
    to LLM or regex detection accordingly.
    """
    from app.core.config_loader import REMEDIATION_DETECTION_MODE
    if REMEDIATION_DETECTION_MODE == "llm":
        return await _detect_remediation_intent_llm(response_text)
    return _detect_alarm_in_response(response_text)


def _build_routing_reason(message: str, agent_hint: str) -> str:
    """Build a human-readable explanation of why this agent was chosen."""
    msg = message.lower()
    keyword_map = {
        'cost':       ['cost', 'spend', 'bill', 'budget', 'pricing', 'expense', 'saving'],
        'cloudwatch': ['alarm', 'cloudwatch', 'metric', 'log', 'monitor', 'performance', 'cpu', 'memory'],
        'security':   ['security', 'finding', 'compliance', 'vulnerability', 'securityhub'],
        'advisor':    ['advisor', 'best practice', 'recommendation', 'trusted', 'optimize'],
        'youtrack':   ['youtrack', 'ticket', 'issue', 'incident', 'task', 'bug'],
        'knowledge':  ['troubleshoot', 'how to', 'guide', 'kb', 'fix', 'resolve'],
    }
    if agent_hint in keyword_map:
        matched = [k for k in keyword_map[agent_hint] if k in msg]
        if matched:
            return f"Keywords detected: {', '.join(matched[:4])}"
    return f"{agent_hint} domain query"


async def _process_chat_async(request_id: str, request: ChatRequest, current_user: Dict):
    """
    Background Task that drives a single chat request end-to-end.

    This function is always invoked via asyncio.create_task() so POST /chat can
    return immediately.  All progress is written to DynamoDB via chat_state helpers
    and forwarded to connected SSE clients by get_progress_stream().

    High-level flow:
      1. Staggered asyncio Tasks emit routing/agent_switch/tool_call SSE events to
         DynamoDB so the frontend ThinkingDropdown has live progress before the
         AgentCore response arrives.
      2. Try direct routing: if the query maps to a single specialist domain, invoke
         that specialist's Runtime ARN directly (saves 45-90 s vs Supervisor roundtrip).
      3. Fallback to Supervisor Runtime streaming.  SSE events from the stream are
         forwarded atomically to DynamoDB (append_streaming_event + set_streaming_content).
      4. After the response arrives, check whether it describes active alarms/issues
         (via _should_trigger_remediation) and optionally start a workflow.
      5. Call complete_request() or fail_request() to unblock polling clients.

    Args:
        request_id: UUID that identifies this request in DynamoDB.
        request: Validated ChatRequest body.
        current_user: Decoded JWT claims dict from get_current_user().
    """
    import os
    from app.core.agentcore_client import get_agentcore_client
    from app.core.workspace_context import get_workspace_context
    from app.services.chat_state import (
        update_progress, complete_request, fail_request,
        append_streaming_event, append_streaming_events, set_streaming_content
    )

    agent_hint = _detect_agent_stage(request.message)
    agent_messages = {
        'cost':        'Querying Cost Explorer agent',
        'cloudwatch':  'Querying CloudWatch monitoring agent',
        'security':    'Scanning with Security Hub agent',
        'youtrack':    'Managing issues with YouTrack agent',
        'advisor':     'Checking Trusted Advisor recommendations',
        'knowledge':   'Searching knowledge base',
        'supervisor':  'Processing with Supervisor agent',
    }
    tool_name_map = {
        'cost': 'analyze_costs', 'cloudwatch': 'check_cloudwatch',
        'security': 'check_security', 'advisor': 'check_advisor',
        'youtrack': 'manage_youtrack', 'knowledge': 'search_knowledge',
        'supervisor': 'supervisor',
    }

    try:
        SUPERVISOR_RUNTIME_ARN = os.getenv("SUPERVISOR_RUNTIME_ARN")
        AWS_REGION = os.getenv("AWS_REGION", "us-east-1")

        if not SUPERVISOR_RUNTIME_ARN:
            raise Exception("SUPERVISOR_RUNTIME_ARN not configured")

        user_id = current_user.get("user_id", current_user.get("sub"))
        # Per-conversation session ID ties STM (short-term memory) to this browser tab's
        # conversation.  If the frontend sends a conversation_id the session is stable;
        # without it we fall back to a daily-rotating session so at least same-day
        # turns are grouped.  LTM always persists via actor_id regardless.
        if not request.conversation_id:
            logger.warning(f"No conversation_id in chat request from user {user_id} — falling back to daily session")
        session_account = request.account_name or "default"
        session_id = (
            f"msp-{user_id}-{session_account}-{request.conversation_id}"
            if request.conversation_id
            else _user_session_id(user_id, session_account)
        )

        workspace = get_workspace_context()
        if request.account_name and request.account_name != "default":
            workspace.set_current_account(request.account_name)
        else:
            workspace.clear_context()

        account_name = request.account_name or "default"

        # Build rich routing reasoning for ThinkingDropdown
        query_snippet = request.message[:80] + ('...' if len(request.message) > 80 else '')
        routing_reason = _build_routing_reason(request.message, agent_hint)
        expected_agents = _detect_multi_agents(request.message)
        specialist_tool = tool_name_map.get(agent_hint, agent_hint)

        # Steps 1-4 below fire staggered SSE progress events to DynamoDB so that the
        # frontend ThinkingDropdown shows live activity instead of a blank spinner
        # while the AgentCore Runtime call is in flight.  The tasks are cancelled
        # immediately if a response arrives before the timer fires (avoids duplicate
        # events on fast responses).

        # Emit step 1: Supervisor analyzing (immediate)
        append_streaming_event(request_id, {
            "event": "progress",
            "data": {"stage": "routing", "message": f"Supervisor analyzing: \"{query_snippet}\""}
        })

        # Emit step 2: Routing decision with reason (after 1s)
        async def _emit_routing():
            await asyncio.sleep(1)
            update_progress(request_id, "routing", "Routing to specialist agent")
            append_streaming_events(request_id, [
                {
                    "event": "agent_switch",
                    "data": {
                        "from_agent": "supervisor",
                        "to_agent": agent_hint,
                        "message": f"Routing to {agent_hint} specialist",
                        "routing_reason": routing_reason,
                        "agent_index": 1,
                        "agent_count": len(expected_agents) if len(expected_agents) > 1 else 1,
                    }
                },
                {
                    "event": "tool_call",
                    "data": {
                        "tool_name": specialist_tool,
                        "agent": agent_hint,
                        "routing_reason": query_snippet,
                    }
                },
            ])

        # Emit step 3: Execution progress (after 3s)
        async def _emit_delegating():
            await asyncio.sleep(3)
            exec_msg = agent_messages.get(agent_hint, f"{agent_hint} agent processing")
            update_progress(request_id, "delegating", exec_msg)
            append_streaming_event(request_id, {
                "event": "progress",
                "data": {"stage": "delegating", "message": exec_msg}
            })

        # Emit step 4: Waiting (after 15s)
        async def _emit_waiting():
            await asyncio.sleep(15)
            update_progress(request_id, "waiting", "Agent is analyzing data and generating response")
            append_streaming_event(request_id, {
                "event": "progress",
                "data": {"stage": "waiting", "message": "Agent is analyzing data and generating response"}
            })

        _progress_tasks = [
            asyncio.create_task(_emit_routing()),
            asyncio.create_task(_emit_delegating()),
            asyncio.create_task(_emit_waiting()),
        ]

        # For multi-domain queries, emit a separate agent_switch event per specialist
        # so the ThinkingDropdown shows each agent being invoked in sequence.
        # Delays are staggered (5 s, 17 s, 29 s, …) to roughly match real agent latency.
        if len(expected_agents) > 1:
            for idx, agent_key in enumerate(expected_agents):
                delay = 5 + idx * 12
                agent_msg = agent_messages.get(agent_key, f"Querying {agent_key} agent")
                labeled_msg = agent_msg.replace("...", f"... ({idx + 1}/{len(expected_agents)})")

                async def _fire_multi_agent(msg=labeled_msg, d=delay, ak=agent_key, i=idx):
                    await asyncio.sleep(d)
                    update_progress(request_id, "delegating", msg)
                    if i > 0:
                        prev_agent = expected_agents[i - 1]
                        append_streaming_event(request_id, {
                            "event": "agent_switch",
                            "data": {
                                "from_agent": prev_agent,
                                "to_agent": ak,
                                "message": f"Querying {ak} specialist ({i + 1}/{len(expected_agents)})",
                                "routing_reason": f"Multi-domain query requires {ak} data",
                                "agent_index": i + 1,
                                "agent_count": len(expected_agents),
                            }
                        })

                _progress_tasks.append(asyncio.create_task(_fire_multi_agent()))

        async def _complete_with_workflow(resp: str, atype: str) -> None:
            """Shared finalization for both direct-routing and Supervisor paths."""
            wf_triggered = False
            wf_id = None
            alarm_detected = await _should_trigger_remediation(resp)
            logger.info(f"Workflow check [{request_id}]: enabled={request.workflow_enabled}, agent={atype!r}, alarm_detected={alarm_detected}")
            # In LLM mode, allow security/cost/advisor responses to trigger workflow too
            from app.core.config_loader import REMEDIATION_DETECTION_MODE
            agent_qualifies = (
                "cloudwatch" in atype.lower()
                or (REMEDIATION_DETECTION_MODE == "llm" and atype.lower() in ("security", "cost", "advisor", "supervisor"))
            )
            if request.workflow_enabled and agent_qualifies and alarm_detected:
                try:
                    workflow_service = get_workflow_service()
                    wr = await workflow_service.start_workflow(
                        request.message,
                        request.account_name,
                        full_automation=request.full_automation,
                        has_alarm=True,
                        cloudwatch_response=resp,
                        user_id=user_id,
                        session_id=session_id
                    )
                    logger.info(f"Workflow start result [{request_id}]: {wr}")
                    if wr.get("success") and wr.get("requires_approval"):
                        wf_id = wr["workflow_id"]
                        wf_triggered = True
                        if request.full_automation:
                            resp += "\n\n---\n\n**Full Automation Mode Active**\n\nRemediation steps will be executed automatically."
                except Exception as e:
                    logger.warning(f"Workflow start failed [{request_id}]: {e}")
            complete_request(request_id, {
                "success": True,
                "content": resp,
                "agent_type": atype,
                "workflow_triggered": wf_triggered,
                "workflow_id": wf_id,
            })

        # Load STM and LTM concurrently so memory lookups do not stack linearly on every turn.
        memory_context_prefix = ""
        ltm_context = ""
        memory_id = settings.MEMORY_ID
        ltm_strategy_id = _get_semantic_strategy_id()

        async def _load_stm_context() -> str:
            if not memory_id:
                return ""
            try:
                mem_client = _get_memory_client()
                if not mem_client:
                    return ""
                turns = await asyncio.to_thread(
                    mem_client.get_last_k_turns,
                    memory_id=memory_id,
                    actor_id=user_id,
                    session_id=session_id,
                    k=3,
                )
                if not turns:
                    return ""
                lines = []
                for turn in turns:
                    for msg in turn:
                        role = msg.get('role', '')
                        content = msg.get('content', {}).get('text', '')
                        content = _truncate_for_context(content, role)
                        lines.append(f"{role}: {content}")
                return "Previous conversation:\n" + "\n".join(lines) + "\n\n"
            except Exception as mem_err:
                logger.warning(f"Failed to load memory context: {mem_err}")
                return ""

        async def _load_ltm_context() -> str:
            if not (memory_id and ltm_strategy_id):
                return ""
            try:
                mem_client = _get_memory_client()
                if not mem_client:
                    return ""
                namespace = f"/strategy/{ltm_strategy_id}/actor/{user_id}/account/{account_name}/"
                records = await asyncio.to_thread(
                    mem_client.retrieve_memories,
                    memory_id=memory_id,
                    namespace=namespace,
                    query=request.message,
                    top_k=5,
                )
                if not records:
                    return ""
                facts = [r.get("content", {}).get("text", "") for r in records]
                facts = [f for f in facts if f]
                if not facts:
                    return ""
                logger.info(f"LTM retrieval: {len(facts)} facts for {request_id}")
                return "Relevant context from previous conversations:\n" + "\n".join(f"- {f}" for f in facts[:5]) + "\n\n"
            except Exception as ltm_err:
                logger.warning(f"LTM retrieval failed (non-fatal): {ltm_err}")
                return ""

        memory_context_prefix, ltm_context = await asyncio.gather(
            _load_stm_context(),
            _load_ltm_context(),
        )

        # --- Direct routing: bypass Supervisor for unambiguous single-domain queries ---
        # Saves 45-90 s by calling the specialist A2A Runtime ARN directly, skipping
        # the Supervisor's tool-selection roundtrip.  Credential injection is identical
        # to the Supervisor path: account_name is embedded in a metadata JSON prefix that
        # context_tools._extract_metadata_prompt() reads on the specialist side.
        # Falls back to Supervisor if the specialist ARN is not configured or returns None.
        if agent_hint != 'supervisor':
            try:
                direct_router = get_direct_router()
                if direct_router.can_route_directly(agent_hint):
                    logger.info(f"Direct routing to {agent_hint} for {request_id}")
                    enriched_prompt = ltm_context + memory_context_prefix + request.message
                    direct_result = await direct_router.invoke_specialist(
                        agent_key=agent_hint,
                        prompt=enriched_prompt,
                        account_name=account_name,
                        region=AWS_REGION,
                        session_id=session_id,
                    )
                    if direct_result is not None:
                        response = direct_result["response"]
                        agent_type = direct_result["agent_type"]

                        if response:
                            set_streaming_content(request_id, response)
                            response_preview = response[:150] + ('...' if len(response) > 150 else '')
                            append_streaming_event(request_id, {
                                "event": "tool_call",
                                "data": {
                                    "tool_name": "result",
                                    "agent": agent_type,
                                    "status": "complete",
                                    "result_preview": response_preview,
                                }
                            })

                        # Save turn to memory so Supervisor queries can reference it later
                        if memory_id and response:
                            try:
                                mem_client = _get_memory_client()
                                if mem_client:
                                    mem_client.create_event(
                                        memory_id=memory_id,
                                        actor_id=user_id,
                                        session_id=session_id,
                                        messages=[(request.message, "USER"), (response, "ASSISTANT")]
                                    )
                            except Exception as mem_save_err:
                                logger.warning(f"Failed to save direct-route turn to memory: {mem_save_err}")

                        for t in _progress_tasks:
                            t.cancel()
                        await _complete_with_workflow(response, agent_type)
                        return
                    else:
                        logger.info(f"DirectRouter returned None for {agent_hint}, falling back to Supervisor")
            except Exception as dr_err:
                logger.warning(f"Direct routing failed for {agent_hint}, falling back to Supervisor: {dr_err}")
        # --- End direct routing ---

        # Cancel staggered SSE progress tasks — the Supervisor streaming path emits its
        # own agent_switch/tool_call events, so the pre-emptive timers would duplicate them.
        for t in _progress_tasks:
            t.cancel()

        # Invoke Supervisor via streaming; fall back to non-streaming on error
        update_progress(request_id, "delegating", agent_messages.get(agent_hint, "Processing with Supervisor agent"))
        agentcore = get_agentcore_client(region=AWS_REGION)

        payload = {
            "prompt": request.message,
            "account_name": account_name,
            "workflow_enabled": request.workflow_enabled,
            "full_automation": request.full_automation,
            "session_id": session_id,
            "user_context": {
                "user_id": user_id,
                "email": current_user.get("email"),
                "account_name": account_name
            },
        }

        response = ""
        agent_type = "supervisor"
        streaming_succeeded = False
        content_chunk_count = 0
        last_stream_flush_at = asyncio.get_running_loop().time()
        last_reasoning_flag = False

        def _should_flush_stream_buffer(chunk: str) -> bool:
            nonlocal last_stream_flush_at, content_chunk_count
            now = asyncio.get_running_loop().time()
            if len(chunk) >= 160:
                return True
            if content_chunk_count % 8 == 0:
                return True
            if now - last_stream_flush_at >= 0.35:
                return True
            return False

        def _flush_stream_buffer(force: bool = False) -> None:
            nonlocal last_stream_flush_at
            if response and force:
                set_streaming_content(request_id, response)
                last_stream_flush_at = asyncio.get_running_loop().time()

        try:
            # Stream SSE events from the Supervisor Runtime and forward each one to
            # DynamoDB so the polling SSE endpoint (get_progress_stream) can relay
            # them to the browser in near real-time.
            async for evt in agentcore.invoke_runtime_stream(
                runtime_arn=SUPERVISOR_RUNTIME_ARN,
                payload=payload,
                session_id=session_id,
            ):
                event_name = evt.get("event", "")
                event_data = evt.get("data", {})

                if event_name == "error":
                    logger.warning(f"Streaming error for {request_id}: {event_data.get('message')}")
                    break

                if event_name in ("agent_switch", "tool_call", "progress"):
                    append_streaming_event(request_id, evt)
                    if event_name == "agent_switch":
                        to_agent = event_data.get("to_agent", "")
                        if to_agent:
                            agent_type = to_agent
                            update_progress(request_id, "delegating",
                                            agent_messages.get(to_agent, f"{to_agent} agent processing"))
                elif event_name == "content":
                    chunk = event_data.get("text", "")
                    if chunk:
                        response += chunk
                        content_chunk_count += 1
                        if _should_flush_stream_buffer(chunk):
                            set_streaming_content(request_id, response)
                            last_stream_flush_at = asyncio.get_running_loop().time()
                        if event_data.get("agent_type"):
                            agent_type = event_data["agent_type"]
                        # Persist reasoning flag so SSE poller can forward it
                        current_reasoning_flag = bool(event_data.get("is_reasoning"))
                        if current_reasoning_flag != last_reasoning_flag:
                            append_streaming_event(request_id, {
                                "event": "content_meta",
                                "data": {"is_reasoning": current_reasoning_flag, "agent_type": event_data.get("agent_type", "")}
                            })
                            last_reasoning_flag = current_reasoning_flag
                elif event_name == "complete":
                    complete_response = event_data.get("response", response)
                    complete_agent = event_data.get("agent_type", agent_type)
                    if complete_response:
                        response = complete_response
                    if complete_agent:
                        agent_type = complete_agent
                    streaming_succeeded = True
                    break

            if response:
                _flush_stream_buffer(force=True)

        except Exception as stream_err:
            logger.warning(f"Streaming invoke failed for {request_id}: {stream_err}")

        # Streaming failed (connection error, cold-start timeout, etc.) — retry with a
        # single blocking invoke_runtime() call so the request still completes.
        if not streaming_succeeded:
            logger.info(f"Falling back to non-streaming invoke for {request_id}")
            result = await agentcore.invoke_runtime(
                runtime_arn=SUPERVISOR_RUNTIME_ARN,
                payload=payload,
                session_id=session_id,
            )
            response = result.get("response", "")
            agent_type = result.get("agent_type", "supervisor")

        await _complete_with_workflow(response, agent_type)
        
    except Exception as e:
        logger.error(f"Error processing chat {request_id}: {e}", exc_info=True)
        fail_request(request_id, _safe_error_message(e))


async def _process_workflow_automation_async(request_id: str, workflow_id: str, current_user: Dict):
    """Background processor for full workflow automation."""
    from app.services.chat_state import update_progress, complete_request, fail_request
    from app.services.workflow_service import get_workflow_service
    
    try:
        update_progress(request_id, "routing", "Starting full automation workflow")
        await asyncio.sleep(2)
        update_progress(request_id, "delegating", "Step 1/5: Creating YouTrack ticket")
        await asyncio.sleep(1)
        workflow_service = get_workflow_service()
        result = await workflow_service.execute_full_automation(workflow_id, use_dynamic=True)
        complete_request(request_id, {
            "success": result.get("success", False),
            "content": result.get("message", "Automation completed"),
            "agent_type": "workflow_automation",
            "workflow_complete": True,
            "step_results": result.get("result", {}).get("steps", [])
        })
    except Exception as e:
        logger.error(f"Error in workflow automation {request_id}: {e}", exc_info=True)
        fail_request(request_id, _safe_error_message(e))


async def _process_workflow_step_async(request_id: str, workflow_id: str, step_type: str, current_user: Dict):
    """Background processor for individual workflow step approvals."""
    from app.services.chat_state import update_progress, complete_request, fail_request, append_streaming_event
    from app.services.workflow_service import get_workflow_service

    step_messages = {
        "youtrack": "Creating YouTrack ticket",
        "kb_search": "Searching knowledge base",
        "remediation": "Executing remediation",
        "closure": "Closing YouTrack ticket",
        "full_auto": "Running full automation",
    }

    try:
        update_progress(request_id, "executing", step_messages.get(step_type, "Processing workflow step..."))
        workflow_service = get_workflow_service()

        if step_type == "full_auto":
            # Track per-step status to detect mutations
            # (workflow_graph mutates existing dicts from "executing" -> "completed")
            step_statuses = {}  # {step_num: last_seen_status}

            def on_step_progress(results):
                steps = results.get("steps", [])
                for i, step in enumerate(steps):
                    step_num = step.get("step_num", i + 1)
                    current_status = step.get("status", "")
                    prev_status = step_statuses.get(step_num)

                    # Emit if new step (prev_status is None) or status changed
                    if current_status != prev_status:
                        step_statuses[step_num] = current_status
                        append_streaming_event(request_id, {
                            "event": "progress",
                            "data": {
                                "type": "workflow_step",
                                "step_num": step_num,
                                "step_name": step.get("step") or step.get("message", ""),
                                "status": current_status,
                                "result": (step.get("result", "") or "")[:2000] if current_status == "completed" else "",
                                "message": step.get("message", ""),
                            }
                        })

            result = await workflow_service.approve_step(workflow_id, step_type, progress_callback=on_step_progress)
        else:
            result = await workflow_service.approve_step(workflow_id, step_type)

        complete_request(request_id, result)
    except Exception as e:
        logger.error(f"Error in workflow step {step_type} for {request_id}: {e}", exc_info=True)
        fail_request(request_id, _safe_error_message(e))


# Auth token endpoints — no JWT required (these establish the session)
_REFRESH_COOKIE = "msp_refresh_token"
_COOKIE_MAX_AGE = 30 * 24 * 60 * 60  # 30 days, matches Cognito refresh_token_validity


class SetRefreshRequest(BaseModel):
    refresh_token: str


@router.post("/auth/set-refresh")
async def auth_set_refresh(body: SetRefreshRequest, response: Response):
    """
    Store the Cognito refresh token in an httpOnly cookie.
    Called once after sign-in so the refresh token never lives in localStorage.
    """
    response.set_cookie(
        key=_REFRESH_COOKIE,
        value=body.refresh_token,
        httponly=True,
        secure=True,       # HTTPS only
        samesite="none",   # cross-site: cloudfront.net → amazonaws.com
        max_age=_COOKIE_MAX_AGE,
        path="/",
    )
    return {"success": True}


@router.post("/auth/restore")
async def auth_restore(request: Request):
    """
    Restore a session from the httpOnly refresh cookie.
    Called on page load to re-hydrate in-memory tokens without touching localStorage.
    Returns idToken + accessToken in the response body (not cookies).
    """
    import boto3 as _boto3
    refresh_token = request.cookies.get(_REFRESH_COOKIE)
    if not refresh_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="No refresh token cookie")

    try:
        cognito = _boto3.client("cognito-idp", region_name=settings.AWS_REGION)
        result = cognito.initiate_auth(
            AuthFlow="REFRESH_TOKEN_AUTH",
            AuthParameters={"REFRESH_TOKEN": refresh_token},
            ClientId=settings.COGNITO_CLIENT_ID,
        )
        auth_result = result["AuthenticationResult"]
        id_token = auth_result["IdToken"]
        access_token = auth_result["AccessToken"]

        # Decode user info from the IdToken without verifying (already trusted via Cognito)
        import base64, json as _json
        payload_b64 = id_token.split(".")[1]
        # Add padding if needed
        payload_b64 += "=" * (4 - len(payload_b64) % 4)
        payload = _json.loads(base64.b64decode(payload_b64))

        response = JSONResponse({
            "success": True,
            "idToken": id_token,
            "accessToken": access_token,
            "user": {
                "userId": payload.get("sub"),
                "email": payload.get("email") or payload.get("cognito:username"),
                "username": payload.get("cognito:username") or payload.get("email"),
            },
        })

        # Rotate the cookie if Cognito issued a new refresh token
        new_refresh = auth_result.get("RefreshToken")
        if new_refresh:
            response.set_cookie(
                key=_REFRESH_COOKIE, value=new_refresh,
                httponly=True, secure=True, samesite="none",
                max_age=_COOKIE_MAX_AGE, path="/",
            )
        return response

    except Exception as e:
        err_code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
        logger.warning(f"Session restore failed: {e}")
        http_status = status.HTTP_401_UNAUTHORIZED if err_code in ("NotAuthorizedException", "InvalidParameterException") else status.HTTP_500_INTERNAL_SERVER_ERROR
        raise HTTPException(status_code=http_status, detail="Session restore failed")


@router.post("/auth/logout")
async def auth_logout(response: Response):
    """Clear the httpOnly refresh token cookie on sign-out."""
    response.delete_cookie(key=_REFRESH_COOKIE, path="/", httponly=True, secure=True, samesite="none")
    return {"success": True}


@router.get("/chat/history")
async def get_chat_history(
    k: int = 10,
    conversation_id: Optional[str] = None,
    account_name: Optional[str] = Query(default="default"),
    current_user: Dict = Depends(get_current_user),
):
    """Return the last k conversation turns from AgentCore Memory for the current user."""
    k = min(k, 50)  # Cap to prevent unbounded memory fetches

    # Validate conversation_id format (same rule as ChatRequest validator)
    if conversation_id is not None:
        conversation_id = conversation_id.strip().lower()
        if not _CONVERSATION_ID_PATTERN.match(conversation_id):
            raise HTTPException(status_code=400, detail="conversation_id must be a valid UUID")

    normalized_account_name = _sanitize_account_name((account_name or "default").strip()) or "default"

    memory_id = settings.MEMORY_ID
    if not memory_id:
        return {"success": True, "messages": []}

    user_id = current_user.get("user_id", current_user.get("sub"))
    session_id = (
        f"msp-{user_id}-{normalized_account_name}-{conversation_id}"
        if conversation_id
        else _user_session_id(user_id, normalized_account_name)
    )

    try:
        mem_client = _get_memory_client()
        if not mem_client:
            return {"success": True, "messages": []}

        turns = mem_client.get_last_k_turns(
            memory_id=memory_id, actor_id=user_id, session_id=session_id, k=k
        )
        if not turns:
            return {"success": True, "messages": []}

        messages = []
        for turn in turns:
            for msg in turn:
                role = msg.get("role", "")
                content = msg.get("content", {}).get("text", "")
                if not content:
                    continue
                sender = "user" if role.upper() == "USER" else "agent"
                messages.append({
                    "id": str(uuid.uuid4()),
                    "sender": sender,
                    "content": content,
                    "agentType": None,  # Original agent type not stored in memory
                    "timestamp": msg.get("timestamp", ""),
                })
        return {"success": True, "messages": messages}
    except Exception as e:
        logger.warning(f"Failed to load chat history: {e}")
        return {"success": True, "messages": []}


# Routes
@router.get("/me")
async def get_user_info(current_user: Dict = Depends(get_current_user)):
    """
    GET /me — return the authenticated user's JWT claims.

    Auth: Bearer JWT (Cognito).
    Response: {user: {user_id, email, …}, authenticated: true}
    """
    return {"user": current_user, "authenticated": True, "message": "Token is valid"}


@router.get("/msp-principal")
async def get_msp_principal(current_user: Dict = Depends(get_current_user)):
    """
    GET /msp-principal — return the MSP ECS task IAM principal ARN and account ID.

    Auth: Bearer JWT (Cognito).
    Response: {success, principal_arn, account_id}
    Used by the frontend to display which MSP identity is making cross-account calls.
    """
    try:
        return {
            "success": True,
            "principal_arn": get_current_msp_principal_arn(),
            "account_id": get_current_msp_account_id()
        }
    except Exception as e:
        logger.warning(f"MSP principal lookup failed: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to get MSP principal")


@router.post("/chat")
async def send_chat_message(request: ChatRequest, current_user: Dict = Depends(get_current_user)):
    """
    POST /chat — submit a chat message for async processing.

    Auth: Bearer JWT (Cognito).
    Request body: ChatRequest {message, account_name, workflow_enabled, full_automation, conversation_id}
    Response: {request_id, status: "processing"}

    Immediately returns a request_id and spawns _process_chat_async as a background Task.
    Clients poll GET /chat/{request_id} or stream GET /chat/{request_id}/stream.
    """
    from app.services.chat_state import create_request
    request_id = str(uuid.uuid4())
    user_id = current_user.get("user_id", current_user.get("sub"))
    agent_hint = _detect_agent_stage(request.message)
    create_request(request_id, user_id, agent_hint)
    asyncio.create_task(_process_chat_async(request_id, request, current_user))
    return {"request_id": request_id, "status": "processing"}


@router.get("/chat/{request_id}")
async def get_chat_result(
    request_id: str,
    include_streaming_events: bool = Query(default=False),
    current_user: Dict = Depends(get_current_user),
):
    """
    GET /chat/{request_id} — poll once for a chat request's current state.

    Auth: Bearer JWT (Cognito).
    Response: {request_id, status, progress, result, streaming_events?}
    Status values: "processing" | "complete" | "error"
    Returns 404 if the request_id is not found or belongs to a different user.
    """
    from app.services.chat_state import get_request
    user_id = current_user.get("user_id", current_user.get("sub"))
    entry = get_request(request_id, user_id, include_streaming_events=include_streaming_events)
    if not entry:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Request not found or access denied")
    payload = {
        "request_id": request_id,
        "status": entry["status"],
        "progress": entry["progress"],
        "result": entry.get("result"),
    }
    if include_streaming_events:
        payload["streaming_events"] = entry.get("streaming_events", [])
    return payload


@router.get("/chat/{request_id}/stream")
async def stream_chat_result(request_id: str, current_user: Dict = Depends(get_current_user)):
    """
    GET /chat/{request_id}/stream — Server-Sent Events stream for a chat request.

    Auth: Bearer JWT (Cognito).
    Media type: text/event-stream

    Delegates to chat_state.get_progress_stream() which polls DynamoDB at 300 ms
    intervals and yields SSE-formatted strings.  Event types forwarded:
      progress, agent_switch, tool_call, content, complete, error.

    X-Accel-Buffering: no disables nginx proxy buffering so chunks reach the browser
    immediately.  API Gateway has a 29 s idle timeout; a heartbeat comment is emitted
    every 20 s to prevent the connection from being closed prematurely.
    """
    from app.services.chat_state import get_progress_stream
    user_id = current_user.get("user_id", current_user.get("sub"))
    return StreamingResponse(
        get_progress_stream(request_id, user_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@router.get("/health/protected")
async def protected_health_check(current_user: Dict = Depends(get_current_user)):
    return {"status": "healthy", "authenticated": True, "user_id": current_user["user_id"], "email": current_user["email"], "message": "Protected endpoint is working"}


@router.get("/accounts")
async def list_accounts(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    current_user: Dict = Depends(get_current_user),
):
    """
    GET /accounts — paginated list of registered customer accounts.

    Auth: Bearer JWT (Cognito).
    Query params: page (default 1), page_size (1-100, default 50)
    Response: {success, accounts: [...], total, page, page_size}

    A synthetic "Customer-POC" entry is always prepended so the frontend
    can select the MSP's own account without special-casing.
    """
    try:
        account_service = get_account_service()
        result = await account_service.list_accounts()
        if result["success"]:
            accounts = [{"id": "default", "name": "Customer-POC", "type": "msp", "status": "active"}]
            for account in result["accounts"]:
                accounts.append({
                    "id": account["id"], "name": account["name"],
                    "account_id": account["account_id"], "type": "customer",
                    "status": account["status"], "role_name": account["role_name"],
                    "external_id": account["external_id"],
                    "created_at": account.get("created_at"),
                    "needs_refresh": account["needs_refresh"],
                    "last_validated_at": account.get("last_validated_at"),
                    "health_source": account.get("health_source"),
                })
            total = len(accounts)
            start = (page - 1) * page_size
            page_accounts = accounts[start: start + page_size]
            return {"success": True, "accounts": page_accounts, "total": total, "page": page, "page_size": page_size}
        else:
            return {"success": True, "accounts": [{"id": "default", "name": "Customer-POC", "type": "msp", "status": "active"}], "total": 1, "page": 1, "page_size": page_size, "warning": result.get("message")}
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to list accounts")


@router.post("/accounts/prepare")
async def prepare_account(request: Dict, current_user: Dict = Depends(get_current_user)):
    """
    POST /accounts/prepare — validate cross-account IAM access before adding an account.

    Auth: Bearer JWT (Cognito).
    Request body: {account_name: str}
    Response: {success, message, ...}

    Performs an STS AssumeRole dry-run to confirm the MSP role trust policy is correct
    before the account is stored.
    """
    try:
        account_name = request.get("account_name")
        if not account_name:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="account_name is required")
        account_service = get_account_service()
        result = await account_service.prepare_account(account_name)
        if result["success"]:
            return result
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result.get("message", "Preparation failed"))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Account preparation failed")


@router.post("/accounts")
async def create_account(request: AccountCreateRequest, current_user: Dict = Depends(get_current_user)):
    """
    POST /accounts — register a new customer AWS account.

    Auth: Bearer JWT (Cognito).
    Request body: AccountCreateRequest {account_name, account_id, description?}
    Response 200: {success, message, account}
    Response 400: if account already exists or IAM role not accessible.
    """
    try:
        account_service = get_account_service()
        result = await account_service.create_account(request.account_name, request.account_id, request.description)
        if result["success"]:
            return {"success": True, "message": result["message"], "account": result["account"]}
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result["message"])
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Account creation failed: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Account creation failed")


@router.put("/accounts/{account_name}")
async def rename_account(account_name: str, request: AccountRenameRequest, current_user: Dict = Depends(get_current_user)):
    """
    PUT /accounts/{account_name} - update the customer-facing display name only.

    Auth: Bearer JWT (Cognito).
    Path param remains the stable internal account key used for secrets and IAM.
    """
    account_name = _sanitize_account_name(account_name)
    try:
        account_service = get_account_service()
        result = await account_service.update_account_display_name(account_name, request.display_name)
        if result.get("success"):
            return result
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result.get("message", "Account rename failed"))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Account rename failed: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Account rename failed")


@router.delete("/accounts/{account_name}")
async def delete_account(account_name: str, current_user: Dict = Depends(get_current_user)):
    """
    DELETE /accounts/{account_name} — remove a customer account registration.

    Auth: Bearer JWT (Cognito).
    Path param: account_name (sanitized — unsafe chars stripped).
    Response 200: {success, message}
    Response 400: if account not found.
    """
    account_name = _sanitize_account_name(account_name)
    try:
        account_service = get_account_service()
        result = await account_service.delete_account(account_name)
        if result.get("success"):
            return {"success": True, "message": result["message"]}
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result.get("message", "Unknown error"))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Account deletion failed: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Account deletion failed")


@router.put("/accounts/{account_name}/refresh")
async def refresh_account(account_name: str, current_user: Dict = Depends(get_current_user)):
    """
    PUT /accounts/{account_name}/refresh — refresh the STS credentials for one account.

    Auth: Bearer JWT (Cognito).
    Path param: account_name (sanitized).
    Response: {success, message, expires_at?}
    """
    account_name = _sanitize_account_name(account_name)
    try:
        account_service = get_account_service()
        result = await account_service.refresh_account(account_name)
        if result["success"]:
            return result
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=result["message"])
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Token refresh failed: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Token refresh failed")


@router.post("/accounts/refresh-all")
async def refresh_all_accounts(current_user: Dict = Depends(get_current_user)):
    """
    POST /accounts/refresh-all — re-issue STS credentials for every registered account.

    Auth: Bearer JWT (Cognito).
    Response: {success, refreshed, failed, accounts}
    Useful to pre-warm credentials before a bulk health check.
    """
    try:
        account_service = get_account_service()
        return await account_service.refresh_all_accounts()
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Refresh all failed")


@router.post("/accounts/{account_name}/switch")
async def switch_account(account_name: str, current_user: Dict = Depends(get_current_user)):
    """
    POST /accounts/{account_name}/switch — set the active account context for this process.

    Auth: Bearer JWT (Cognito).
    Path param: account_name; pass "default" to revert to the MSP account.
    Response: {success, account_name, session?}
    Note: this mutates in-process workspace state; it is safe because the ECS task
    handles one request at a time per asyncio event loop.
    """
    account_name = _sanitize_account_name(account_name)
    try:
        account_service = get_account_service()
        return await account_service.switch_account_context(account_name if account_name != "default" else None)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Account switch failed")


@router.get("/health/summary")
async def get_health_summary(current_user: Dict = Depends(get_current_user)):
    """
    GET /health/summary — AWS Service Health Dashboard summary for active events.

    Auth: Bearer JWT (Cognito).
    Response: {success, events, summary}
    """
    try:
        health_service = get_health_service()
        return await health_service.get_health_summary()
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Health summary failed")


@router.get("/health/outages")
async def get_health_outages(current_user: Dict = Depends(get_current_user)):
    """
    GET /health/outages — current AWS regional outages from the Health API.

    Auth: Bearer JWT (Cognito).
    Response: {success, outages: [...]}
    """
    try:
        health_service = get_health_service()
        return await health_service.get_outages()
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch outages")


@router.get("/health/scheduled")
async def get_health_scheduled(current_user: Dict = Depends(get_current_user)):
    """
    GET /health/scheduled — upcoming AWS scheduled maintenance windows.

    Auth: Bearer JWT (Cognito).
    Response: {success, maintenance: [...]}
    """
    try:
        health_service = get_health_service()
        return await health_service.get_scheduled_maintenance()
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch scheduled maintenance")


@router.get("/health/notifications")
async def get_health_notifications(current_user: Dict = Depends(get_current_user)):
    """
    GET /health/notifications — recent AWS Health event notifications.

    Auth: Bearer JWT (Cognito).
    Response: {success, notifications: [...]}
    """
    try:
        health_service = get_health_service()
        return await health_service.get_notifications()
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch notifications")


@router.get("/security/inventory")
async def get_security_inventory(
    account_name: Optional[str] = Query(default="default"),
    force_refresh: bool = Query(default=False),
    current_user: Dict = Depends(get_current_user),
):
    """
    GET /security/inventory - resource inventory and security posture for the selected account.

    Auth: Bearer JWT (Cognito).
    Query params:
      account_name - selected sidebar account key
      force_refresh - bypass short cache and fetch live inventory
    """
    try:
        if account_name and account_name != "default":
            workspace = get_workspace_context()
            normalized_account_name = _sanitize_account_name(account_name.strip()) or "default"
            if not workspace.set_current_account(normalized_account_name):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Selected account '{normalized_account_name}' does not have active credentials. Refresh the account and try again.",
                )
        else:
            get_workspace_context().clear_context()

        service = get_security_inventory_service()
        return {"success": True, "data": await service.get_inventory(force_refresh=force_refresh)}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        logger.error("Failed to load security inventory: %s", exc, exc_info=True)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Security inventory is temporarily unavailable.")


@router.get("/workflows/pending")
async def get_pending_workflows(current_user: Dict = Depends(get_current_user)):
    """
    GET /workflows/pending — list workflows waiting for human approval.

    Auth: Bearer JWT (Cognito).
    Response: {success, approvals: [{workflow_id, type, query, ...}]}
    Scans DynamoDB for items whose request_id begins with "approval-".
    """
    try:
        workflow_service = get_workflow_service()
        return await workflow_service.get_pending_approvals()
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch pending workflows")


@router.post("/workflows/{workflow_id}/approve/{step_type}")
async def approve_workflow_step(workflow_id: str, step_type: str, current_user: Dict = Depends(get_current_user)):
    """
    POST /workflows/{workflow_id}/approve/{step_type} — approve and execute one workflow step.

    Auth: Bearer JWT (Cognito).
    Path params:
      workflow_id — UUID of the workflow.
      step_type   — one of: youtrack | kb_search | remediation | verification | closure | full_auto
    Response: {success, request_id, status: "processing"}

    Follows the same async fire-and-poll pattern as /chat: work runs in a background
    Task (_process_workflow_step_async) and the client polls via GET /chat/{request_id}.
    """
    try:
        from app.services.chat_state import create_request
        request_id = str(uuid.uuid4())
        user_id = current_user.get("user_id", current_user.get("sub"))
        create_request(request_id, user_id, f"workflow_{step_type}")
        asyncio.create_task(_process_workflow_step_async(request_id, workflow_id, step_type, current_user))
        return {"success": True, "request_id": request_id, "status": "processing"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Step approval failed")


@router.post("/workflows/{workflow_id}/reject/{step_type}")
async def reject_workflow_step(workflow_id: str, step_type: str, current_user: Dict = Depends(get_current_user)):
    """
    POST /workflows/{workflow_id}/reject/{step_type} — reject a pending workflow step.

    Auth: Bearer JWT (Cognito).
    Path params: workflow_id, step_type (same values as approve endpoint).
    Response: {success, message}
    Deletes the "approval-{workflow_id}" DynamoDB item, ending the workflow.
    """
    try:
        workflow_service = get_workflow_service()
        return await workflow_service.reject_step(workflow_id, step_type)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Step rejection failed")


@router.get("/workflows/{workflow_id}/status")
async def get_workflow_status(workflow_id: str, current_user: Dict = Depends(get_current_user)):
    """
    GET /workflows/{workflow_id}/status — current state of a workflow.

    Auth: Bearer JWT (Cognito).
    Response: {success, workflow_id, created_at, has_alarm, pending_approval}
    Returns 404 if the workflow_id is unknown.
    """
    try:
        workflow_service = get_workflow_service()
        result = await workflow_service.get_workflow_status(workflow_id)
        if result.get("success"):
            return result
        else:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=result.get("message"))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Status check failed")


@router.post("/workflows/{workflow_id}/automate")
async def execute_full_automation(workflow_id: str, current_user: Dict = Depends(get_current_user)):
    """
    POST /workflows/{workflow_id}/automate — kick off full end-to-end automation.

    Auth: Bearer JWT (Cognito).
    Response: {success, request_id, status: "processing"}

    Runs all 5 steps (YouTrack + KB in parallel, then Remediation → Verification → Closure)
    in a background Task.  Clients poll GET /chat/{request_id} for completion.
    """
    try:
        from app.services.chat_state import create_request
        request_id = str(uuid.uuid4())
        user_id = current_user.get("user_id", current_user.get("sub"))
        create_request(request_id, user_id, "workflow_automation")
        asyncio.create_task(_process_workflow_automation_async(request_id, workflow_id, current_user))
        return {"success": True, "request_id": request_id, "status": "processing"}
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Automation failed")


@router.get("/workflows/{workflow_id}/progress")
async def get_automation_progress(workflow_id: str, current_user: Dict = Depends(get_current_user)):
    """
    GET /workflows/{workflow_id}/progress — per-step automation progress.

    Auth: Bearer JWT (Cognito).
    Note: Detailed progress tracking is not yet persisted to DynamoDB.
    This endpoint currently returns success: False with a descriptive message.
    Use GET /chat/{request_id}/stream for real-time step events instead.
    """
    try:
        workflow_service = get_workflow_service()
        return await workflow_service.get_automation_progress(workflow_id)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Progress check failed")


# ────────────────────────────────────────────────────────────────────────────
# Cost Management Endpoints
# ────────────────────────────────────────────────────────────────────────────

@router.get("/costs/summary")
async def get_cost_summary(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    """
    GET /costs/summary — comprehensive cost overview for dashboard.

    Auth: Bearer JWT (Cognito).
    Query params:
      start_date: Start date (YYYY-MM-DD) - defaults to 30 days ago
      end_date: End date (YYYY-MM-DD) - defaults to today
    Response: {
      summary: {total_cost, average_monthly, month_over_month_change, trend},
      monthly_costs: {monthly_data, total, average, trend},
      costs_by_service: {services, total},
      costs_by_account: {accounts, total}
    }
    """
    try:
        from app.services.cost_explorer_service import get_cost_explorer_service
        cost_service = get_cost_explorer_service(region=settings.AWS_REGION)
        result = await cost_service.get_cost_summary(start_date, end_date)
        return {"success": True, "data": result}
    except Exception as e:
        logger.error(f"Failed to get cost summary: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Cost summary failed")


@router.get("/costs/monthly")
async def get_monthly_costs(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    """
    GET /costs/monthly — monthly cost trend data.

    Auth: Bearer JWT (Cognito).
    Response: {monthly_data, total, average, trend}
    """
    try:
        from app.services.cost_explorer_service import get_cost_explorer_service
        cost_service = get_cost_explorer_service(region=settings.AWS_REGION)
        result = await cost_service.get_monthly_costs(start_date, end_date)
        return {"success": True, "data": result}
    except Exception as e:
        logger.error(f"Failed to get monthly costs: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Monthly costs failed")


@router.get("/costs/by-service")
async def get_costs_by_service(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    limit: int = Query(10, ge=1, le=50),
    current_user: Dict = Depends(get_current_user),
):
    """
    GET /costs/by-service — costs grouped by AWS service.

    Auth: Bearer JWT (Cognito).
    Query params:
      limit: Number of top services to return (1-50, default 10)
    Response: {services, total}
    """
    try:
        from app.services.cost_explorer_service import get_cost_explorer_service
        cost_service = get_cost_explorer_service(region=settings.AWS_REGION)
        result = await cost_service.get_costs_by_service(start_date, end_date, limit)
        return {"success": True, "data": result}
    except Exception as e:
        logger.error(f"Failed to get costs by service: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Costs by service failed")


@router.get("/costs/by-account")
async def get_costs_by_account(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    account_name: Optional[str] = Query(default="default"),
    current_user: Dict = Depends(get_current_user),
):
    """
    GET /costs/by-account — costs grouped by linked AWS account.

    Auth: Bearer JWT (Cognito).
    Response: {accounts, total}
    """
    try:
        _apply_cost_request_account_context(account_name)
        from app.services.cost_explorer_service import get_cost_explorer_service
        cost_service = get_cost_explorer_service(region=settings.AWS_REGION)
        result = await cost_service.get_costs_by_account(start_date, end_date)
        return {"success": True, "data": result}
    except Exception as e:
        logger.error(f"Failed to get costs by account: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Costs by account failed")


@router.get("/costs/analytics")
async def get_cost_analytics(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    account_name: Optional[str] = Query(default="default"),
    accounts: Optional[str] = Query(None),
    regions: Optional[str] = Query(None),
    services: Optional[str] = Query(None),
    usage_types: Optional[str] = Query(None),
    record_types: Optional[str] = Query(None),
    project: Optional[str] = Query(None),
    environment: Optional[str] = Query(None),
    ownership: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    team: Optional[str] = Query(None),
    cost_center: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    try:
        _apply_cost_request_account_context(account_name)
        from app.services.cost_explorer_service import get_cost_explorer_service
        service = get_cost_explorer_service(region=settings.AWS_REGION)
        data = await _await_service_with_timeout("cost analytics", service.get_dashboard_data(
            start_date=start_date,
            end_date=end_date,
            accounts=accounts,
            regions=regions,
              services=services,
              usage_types=usage_types,
              record_types=record_types,
              project=project,
              environment=environment,
              ownership=ownership,
              type=type,
              team=team,
              cost_center=cost_center,
          ))
        asyncio.create_task(
            service.prewarm_default_views(
                start_date=start_date,
                end_date=end_date,
                accounts=accounts,
                regions=regions,
                services=services,
                usage_types=usage_types,
                record_types=record_types,
                project=project,
                environment=environment,
                ownership=ownership,
                type=type,
                team=team,
                cost_center=cost_center,
            )
        )
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        _raise_cost_api_error("get cost analytics", e)


@router.get("/costs/filters")
async def get_cost_filter_options(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    account_name: Optional[str] = Query(default="default"),
    accounts: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    try:
        _apply_cost_request_account_context(account_name)
        from app.services.cost_explorer_service import get_cost_explorer_service
        service = get_cost_explorer_service(region=settings.AWS_REGION)
        data = await _await_service_with_timeout(
            "cost filters",
            service.get_filter_options(start_date, end_date, accounts=accounts),
            timeout_seconds=15,
        )
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        _raise_cost_api_error("get cost filters", e)


@router.get("/costs/forecast")
async def get_cost_forecast(
    horizon_days: int = Query(30, ge=7, le=365),
    group_by: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    account_name: Optional[str] = Query(default="default"),
    accounts: Optional[str] = Query(None),
    regions: Optional[str] = Query(None),
    services: Optional[str] = Query(None),
    usage_types: Optional[str] = Query(None),
    record_types: Optional[str] = Query(None),
    project: Optional[str] = Query(None),
    environment: Optional[str] = Query(None),
    ownership: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    team: Optional[str] = Query(None),
    cost_center: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    try:
        _apply_cost_request_account_context(account_name)
        from app.services.cost_explorer_service import get_cost_explorer_service
        service = get_cost_explorer_service(region=settings.AWS_REGION)
        data = await _await_service_with_timeout("cost forecast", service.get_forecast(
            horizon_days=horizon_days,
            group_by=group_by,
            start_date=start_date,
            end_date=end_date,
            accounts=accounts,
            regions=regions,
              services=services,
              usage_types=usage_types,
              record_types=record_types,
              project=project,
              environment=environment,
              ownership=ownership,
              type=type,
              team=team,
              cost_center=cost_center,
          ))
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        _raise_cost_api_error("get cost forecast", e)


@router.get("/costs/anomalies")
async def get_cost_anomalies(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    account_name: Optional[str] = Query(default="default"),
    accounts: Optional[str] = Query(None),
    regions: Optional[str] = Query(None),
    services: Optional[str] = Query(None),
    usage_types: Optional[str] = Query(None),
    record_types: Optional[str] = Query(None),
    project: Optional[str] = Query(None),
    environment: Optional[str] = Query(None),
    ownership: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    team: Optional[str] = Query(None),
    cost_center: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    try:
        _apply_cost_request_account_context(account_name)
        from app.services.cost_explorer_service import get_cost_explorer_service
        service = get_cost_explorer_service(region=settings.AWS_REGION)
        data = await _await_service_with_timeout("cost anomalies", service.get_anomalies(
            start_date=start_date,
            end_date=end_date,
            severity=severity,
            accounts=accounts,
            regions=regions,
              services=services,
              usage_types=usage_types,
              record_types=record_types,
              project=project,
              environment=environment,
              ownership=ownership,
              type=type,
              team=team,
              cost_center=cost_center,
          ))
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        _raise_cost_api_error("get cost anomalies", e)


@router.get("/costs/drilldown")
async def get_cost_drilldown(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    path: Optional[str] = Query("service,account"),
    account_name: Optional[str] = Query(default="default"),
    accounts: Optional[str] = Query(None),
    regions: Optional[str] = Query(None),
    services: Optional[str] = Query(None),
    usage_types: Optional[str] = Query(None),
    record_types: Optional[str] = Query(None),
    project: Optional[str] = Query(None),
    environment: Optional[str] = Query(None),
    ownership: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    team: Optional[str] = Query(None),
    cost_center: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    try:
        _apply_cost_request_account_context(account_name)
        from app.services.cost_explorer_service import get_cost_explorer_service
        service = get_cost_explorer_service(region=settings.AWS_REGION)
        data = await _await_service_with_timeout("cost drilldown", service.get_drilldown(
            start_date=start_date,
            end_date=end_date,
            path=path,
            accounts=accounts,
            regions=regions,
              services=services,
              usage_types=usage_types,
              record_types=record_types,
              project=project,
              environment=environment,
              ownership=ownership,
              type=type,
              team=team,
              cost_center=cost_center,
          ))
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        _raise_cost_api_error("get cost drilldown", e)


@router.get("/costs/comparison")
async def get_cost_comparison(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    compare_by: str = Query("service"),
    account_name: Optional[str] = Query(default="default"),
    accounts: Optional[str] = Query(None),
    regions: Optional[str] = Query(None),
    services: Optional[str] = Query(None),
    usage_types: Optional[str] = Query(None),
    record_types: Optional[str] = Query(None),
    project: Optional[str] = Query(None),
    environment: Optional[str] = Query(None),
    ownership: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    team: Optional[str] = Query(None),
    cost_center: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    try:
        _apply_cost_request_account_context(account_name)
        from app.services.cost_explorer_service import get_cost_explorer_service
        service = get_cost_explorer_service(region=settings.AWS_REGION)
        data = await _await_service_with_timeout("cost comparison", service.get_comparison(
            start_date=start_date,
            end_date=end_date,
            compare_by=compare_by,
            accounts=accounts,
            regions=regions,
              services=services,
              usage_types=usage_types,
              record_types=record_types,
              project=project,
              environment=environment,
              ownership=ownership,
              type=type,
              team=team,
              cost_center=cost_center,
          ))
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        _raise_cost_api_error("get cost comparison", e)


@router.post("/reports/generate")
async def generate_cost_report(
    request: CostReportRequest,
    current_user: Dict = Depends(get_current_user),
):
    try:
        from app.services.cost_report_service import get_cost_report_service
        service = get_cost_report_service()
        job = await service.create_report(
            report_name=request.report_name,
            report_type=request.report_type,
            output_format=request.output_format,
            filters=request.filters,
            schedule=request.schedule,
            delivery=request.delivery,
        )
        return {"success": True, "data": job}
    except Exception as e:
        logger.error(f"Failed to generate report: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("/reports/history")
async def get_report_history(current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.cost_report_service import get_cost_report_service
        service = get_cost_report_service()
        return {"success": True, "data": await _await_service_with_timeout("report history", service.list_reports(), timeout_seconds=10)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get report history: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("/reports/{report_id}")
async def get_report_status(report_id: str, current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.cost_report_service import get_cost_report_service
        service = get_cost_report_service()
        return {"success": True, "data": await service.get_report(report_id)}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
    except Exception as e:
        logger.error(f"Failed to get report status: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("/reports/{report_id}/download")
async def download_report(report_id: str, current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.cost_report_service import get_cost_report_service
        service = get_cost_report_service()
        report = await service.get_report(report_id)
        file_path = report.get("file_path")
        if report.get("status") != "completed" or not file_path:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Report is not ready for download")
        return FileResponse(path=file_path, filename=f"{report['name']}.{report['format']}")
    except HTTPException:
        raise
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
    except Exception as e:
        logger.error(f"Failed to download report: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("/reports/list")
async def get_report_list_alias(current_user: Dict = Depends(get_current_user)):
    return await get_report_history(current_user)


@router.get("/billing/preview")
async def get_billing_preview(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    accounts: Optional[str] = Query(None),
    services: Optional[str] = Query(None),
    sync_missing: bool = Query(True),
    current_user: Dict = Depends(get_current_user),
):
    try:
        from app.services.billing_automation_service import get_billing_automation_service

        _clear_billing_request_account_context()
        service = get_billing_automation_service()
        data = await _await_service_with_timeout(
            "billing preview",
            service.get_preview(
                start_date=start_date,
                end_date=end_date,
                accounts=[item.strip() for item in accounts.split(",") if item.strip()] if accounts else None,
                services=[item.strip() for item in services.split(",") if item.strip()] if services else None,
                sync_missing=sync_missing,
            ),
            timeout_seconds=12,
        )
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        _raise_billing_api_error("billing preview", e)


@router.post("/billing/sync/daily")
async def run_daily_billing_sync(
    run_date: Optional[str] = Query(None),
    force: bool = Query(False),
    accounts: Optional[str] = Query(None),
    services: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    try:
        from app.services.billing_automation_service import get_billing_automation_service

        _clear_billing_request_account_context()
        service = get_billing_automation_service()
        data = await service.sync_daily(
            run_date=run_date,
            force=force,
            account_ids=[item.strip() for item in accounts.split(",") if item.strip()] if accounts else None,
            services=[item.strip() for item in services.split(",") if item.strip()] if services else None,
        )
        return {"success": True, "data": data}
    except Exception as e:
        logger.error(f"Failed to run daily billing sync: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.post("/billing/reports/generate")
async def generate_billing_report(
    request: BillingReportRequest,
    current_user: Dict = Depends(get_current_user),
):
    try:
        from app.services.billing_automation_service import get_billing_automation_service

        _clear_billing_request_account_context()
        service = get_billing_automation_service()
        job = await _await_service_with_timeout(
            "billing report queue",
            service.create_report(
                report_name=request.report_name,
                output_format=request.output_format,
                start_date=request.start_date,
                end_date=request.end_date,
                accounts=None,
                services=request.services,
                schedule=request.schedule,
                delivery=request.delivery,
            ),
            timeout_seconds=8,
        )
        return {"success": True, "data": job}
    except HTTPException:
        raise
    except Exception as e:
        _raise_billing_api_error("billing report queue", e)


@router.get("/billing/reports/history")
async def get_billing_report_history(current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.billing_automation_service import get_billing_automation_service

        _clear_billing_request_account_context()
        service = get_billing_automation_service()
        return {"success": True, "data": await _await_service_with_timeout("billing report history", service.list_reports(), timeout_seconds=10)}
    except HTTPException:
        raise
    except Exception as e:
        _raise_billing_api_error("billing report history", e)


@router.get("/billing/reports/{report_id}")
async def get_billing_report_status(report_id: str, current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.billing_automation_service import get_billing_automation_service

        _clear_billing_request_account_context()
        service = get_billing_automation_service()
        return {"success": True, "data": await service.get_report(report_id)}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Billing report not found")
    except Exception as e:
        logger.error(f"Failed to get billing report: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("/billing/reports/{report_id}/download")
async def download_billing_report(report_id: str, current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.billing_automation_service import get_billing_automation_service

        _clear_billing_request_account_context()
        service = get_billing_automation_service()
        report = await service.get_report(report_id)
        file_path = report.get("file_path")
        if report.get("status") != "completed" or not file_path:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Billing report is not ready for download")
        return FileResponse(path=file_path, filename=f"{report['name']}.{report['format']}")
    except HTTPException:
        raise
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Billing report not found")
    except Exception as e:
        logger.error(f"Failed to download billing report: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("/billing/schedules")
async def get_billing_schedules(current_user: Dict = Depends(get_current_user)):
    from app.services.billing_automation_service import get_billing_automation_service

    _clear_billing_request_account_context()
    service = get_billing_automation_service()
    return {"success": True, "data": await service.get_schedule_config()}


@router.put("/billing/schedules")
async def update_billing_schedules(request: BillingScheduleUpdateRequest, current_user: Dict = Depends(get_current_user)):
    from app.services.billing_automation_service import get_billing_automation_service

    _clear_billing_request_account_context()
    service = get_billing_automation_service()
    return {"success": True, "data": await service.update_schedule_config(request.model_dump(exclude_none=True))}


@router.get("/admin/users")
async def list_admin_users(current_user: Dict = Depends(get_current_user)):
    from app.services.platform_admin_service import get_platform_admin_service
    service = get_platform_admin_service()
    return {"success": True, "data": await service.list_users()}


@router.post("/admin/users")
async def create_admin_user(request: AdminUserCreateRequest, current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.platform_admin_service import get_platform_admin_service
        service = get_platform_admin_service()
        actor = current_user.get("email", current_user.get("username", "system"))
        user = await service.create_user(request.name, request.email, request.role, actor)
        return {"success": True, "data": user}
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.put("/admin/users/{user_id}")
async def update_admin_user(user_id: str, request: AdminUserUpdateRequest, current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.platform_admin_service import get_platform_admin_service
        service = get_platform_admin_service()
        actor = current_user.get("email", current_user.get("username", "system"))
        user = await service.update_user(user_id, request.model_dump(), actor)
        return {"success": True, "data": user}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")


@router.delete("/admin/users/{user_id}")
async def delete_admin_user(user_id: str, current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.platform_admin_service import get_platform_admin_service
        service = get_platform_admin_service()
        actor = current_user.get("email", current_user.get("username", "system"))
        return {"success": True, "data": await service.delete_user(user_id, actor)}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")


@router.get("/settings/webhooks")
async def get_webhook_settings(current_user: Dict = Depends(get_current_user)):
    from app.services.platform_admin_service import get_platform_admin_service
    service = get_platform_admin_service()
    return {"success": True, "data": await service.get_webhooks()}


@router.post("/settings/webhooks/configure")
async def configure_webhooks(request: AdminWebhookConfigRequest, current_user: Dict = Depends(get_current_user)):
    from app.services.platform_admin_service import get_platform_admin_service
    service = get_platform_admin_service()
    actor = current_user.get("email", current_user.get("username", "system"))
    data = await service.configure_webhooks(request.model_dump(exclude_none=True), actor)
    return {"success": True, "data": data}


@router.get("/settings")
async def get_platform_settings(current_user: Dict = Depends(get_current_user)):
    from app.services.platform_admin_service import get_platform_admin_service
    service = get_platform_admin_service()
    return {"success": True, "data": await service.get_settings()}


@router.get("/admin/bootstrap")
async def get_admin_bootstrap(current_user: Dict = Depends(get_current_user)):
    from app.services.platform_admin_service import get_platform_admin_service
    account_service = get_account_service()
    admin_service = get_platform_admin_service()
    accounts_result = await account_service.list_accounts()
    accounts = [{"id": "default", "name": "Customer-POC", "type": "msp", "status": "active"}]
    if accounts_result.get("success"):
        for account in accounts_result.get("accounts", []):
            accounts.append({
                "id": account["id"],
                "name": account["name"],
                "account_id": account["account_id"],
                "type": "customer",
                "status": account["status"],
                "role_name": account["role_name"],
                "external_id": account["external_id"],
                "created_at": account.get("created_at"),
                "needs_refresh": account["needs_refresh"],
                "last_validated_at": account.get("last_validated_at"),
                "health_source": account.get("health_source"),
            })
    bootstrap = await admin_service.get_bootstrap()
    bootstrap["accounts"] = accounts
    return {"success": True, "data": bootstrap}


@router.put("/settings")
async def update_platform_settings(request: AdminSettingsUpdateRequest, current_user: Dict = Depends(get_current_user)):
    from app.services.platform_admin_service import get_platform_admin_service
    service = get_platform_admin_service()
    actor = current_user.get("email", current_user.get("username", "system"))
    data = await service.update_settings(request.model_dump(exclude_none=True), actor)
    return {"success": True, "data": data}


@router.get("/admin/audit-logs")
async def get_admin_audit_logs(current_user: Dict = Depends(get_current_user)):
    from app.services.platform_admin_service import get_platform_admin_service
    service = get_platform_admin_service()
    return {"success": True, "data": await service.get_audit_logs()}


@router.get("/alerts")
async def list_alerts(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    from app.services.cost_explorer_service import get_cost_explorer_service
    service = get_cost_explorer_service(region=settings.AWS_REGION)
    anomalies = await service.get_anomalies(start_date=start_date, end_date=end_date, severity=severity)
    alerts = [
        {
            "alert_id": f"anomaly-{index}",
            "type": "Cost Anomaly",
            "severity": item["severity"],
            "timestamp": item["date"],
            "status": "NEW",
            "description": f"Actual {item['actual_cost']} vs expected {item['expected_cost']}",
            "root_causes": item["root_causes"],
        }
        for index, item in enumerate(anomalies["anomalies"], start=1)
    ]
    return {"success": True, "data": alerts}


@router.get("/monitoring/config")
async def get_monitoring_config(current_user: Dict = Depends(get_current_user)):
    from app.services.monitoring_service import get_monitoring_service
    service = get_monitoring_service()
    return {"success": True, "data": await service.get_config()}


@router.put("/monitoring/config")
async def update_monitoring_config(request: MonitoringConfigRequest, current_user: Dict = Depends(get_current_user)):
    from app.services.monitoring_service import get_monitoring_service
    service = get_monitoring_service()
    return {"success": True, "data": await service.update_config(request.model_dump(exclude_none=True))}


@router.get("/monitoring/summary")
async def get_monitoring_summary(current_user: Dict = Depends(get_current_user)):
    from app.services.monitoring_service import get_monitoring_service
    service = get_monitoring_service()
    return {"success": True, "data": await service.get_summary()}


@router.get("/monitoring/incidents")
async def get_monitoring_incidents(
    status: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=500),
    current_user: Dict = Depends(get_current_user),
):
    from app.services.monitoring_service import get_monitoring_service
    service = get_monitoring_service()
    return {"success": True, "data": await service.list_incidents(status=status, limit=limit)}


@router.get("/monitoring/runs")
async def get_monitoring_runs(
    limit: int = Query(50, ge=1, le=200),
    current_user: Dict = Depends(get_current_user),
):
    from app.services.monitoring_service import get_monitoring_service
    service = get_monitoring_service()
    return {"success": True, "data": await service.list_runs(limit=limit)}


@router.get("/monitoring/worker-status")
async def get_monitoring_worker_status(current_user: Dict = Depends(get_current_user)):
    from app.services.monitoring_service import get_monitoring_service
    service = get_monitoring_service()
    return {"success": True, "data": await service.get_worker_status()}


@router.get("/cache/status")
async def get_cache_status(current_user: Dict = Depends(get_current_user)):
    from app.services.cache_service import get_cache_service
    return {"success": True, "data": get_cache_service().status()}


@router.post("/monitoring/evaluate")
async def run_monitoring_evaluation(request: Optional[MonitoringRunRequest] = None, current_user: Dict = Depends(get_current_user)):
    from app.services.monitoring_service import get_monitoring_service
    service = get_monitoring_service()
    actor = current_user.get("email", current_user.get("username", "manual"))
    forced_accounts = request.accounts if request else None
    return {"success": True, "data": await service.queue_manual_evaluation(actor=actor, forced_accounts=forced_accounts)}


@router.post("/alerts/evaluate")
async def evaluate_alert_rules(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    from app.services.cost_explorer_service import get_cost_explorer_service
    from app.services.notification_service import get_notification_service

    cost_service = get_cost_explorer_service(region=settings.AWS_REGION)
    notification_service = get_notification_service()
    anomalies = await cost_service.get_anomalies(start_date=start_date, end_date=end_date, severity=severity)
    deliveries = []
    for item in anomalies["anomalies"]:
        deliveries.extend(
            await notification_service.evaluate_alert(
                alert_type="cost_anomaly",
                severity=item["severity"],
                metric_value=float(item["delta"]),
                context={"message": f"Actual ${item['actual_cost']} vs expected ${item['expected_cost']} on {item['date']}"},
            )
        )
    return {"success": True, "data": deliveries}


@router.get("/alert-rules")
async def list_alert_rules(current_user: Dict = Depends(get_current_user)):
    from app.services.notification_service import get_notification_service
    service = get_notification_service()
    return {"success": True, "data": await service.list_rules()}


@router.post("/alert-rules")
async def create_alert_rule(request: AlertRuleRequest, current_user: Dict = Depends(get_current_user)):
    from app.services.notification_service import get_notification_service
    service = get_notification_service()
    return {"success": True, "data": await service.create_rule(request.model_dump())}


@router.put("/alert-rules/{rule_id}")
async def update_alert_rule(rule_id: str, request: AlertRuleRequest, current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.notification_service import get_notification_service
        service = get_notification_service()
        return {"success": True, "data": await service.update_rule(rule_id, request.model_dump())}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")


@router.delete("/alert-rules/{rule_id}")
async def delete_alert_rule(rule_id: str, current_user: Dict = Depends(get_current_user)):
    try:
        from app.services.notification_service import get_notification_service
        service = get_notification_service()
        await service.delete_rule(rule_id)
        return {"success": True}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rule not found")


@router.post("/notifications/test")
async def test_notification_delivery(request: NotificationTestRequest, current_user: Dict = Depends(get_current_user)):
    from app.services.notification_service import get_notification_service
    service = get_notification_service()
    payload = {
        "webhook_url": request.webhook_url,
        "channel": request.channel_name,
        "to": request.email,
        "message": request.message,
        "title": request.title,
    }
    result = await service.test_channel(request.channel, payload)
    return {"success": result["status"] == "sent", "data": result}


@router.get("/notifications/history")
async def get_notification_history(current_user: Dict = Depends(get_current_user)):
    from app.services.notification_service import get_notification_service
    service = get_notification_service()
    return {"success": True, "data": await service.history()}


@router.get("/dashboard/costs")
async def dashboard_costs_alias(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    account_name: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    return await get_cost_analytics(start_date=start_date, end_date=end_date, account_name=account_name, current_user=current_user)


@router.get("/dashboard/costs/anomalies")
async def dashboard_cost_anomalies_alias(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    account_name: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    return await get_cost_anomalies(start_date=start_date, end_date=end_date, severity=severity, account_name=account_name, current_user=current_user)


@router.get("/dashboard/costs/forecast")
async def dashboard_cost_forecast_alias(
    forecast_months: int = Query(3, ge=1, le=12),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    account_name: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    return await get_cost_forecast(horizon_days=forecast_months * 30, start_date=start_date, end_date=end_date, account_name=account_name, current_user=current_user)


@router.get("/dashboard/costs/comparison")
async def dashboard_cost_comparison_alias(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    compare_by: str = Query("service"),
    account_name: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    return await get_cost_comparison(start_date=start_date, end_date=end_date, compare_by=compare_by, account_name=account_name, current_user=current_user)


@router.get("/dashboard/costs/heatmap")
async def dashboard_cost_heatmap_alias(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    account_name: Optional[str] = Query(None),
    current_user: Dict = Depends(get_current_user),
):
    from app.services.cost_explorer_service import get_cost_explorer_service
    _apply_cost_request_account_context(account_name)
    service = get_cost_explorer_service(region=settings.AWS_REGION)
    data = await service.get_forecast(horizon_days=30, start_date=start_date, end_date=end_date, group_by="service")
    return {"success": True, "data": data}


@router.post("/infracost/estimate")
async def estimate_infrastructure_cost(request: InfracostEstimateRequest, current_user: Dict = Depends(get_current_user)):
    from app.services.infracost_service import get_infracost_service
    service = get_infracost_service()
    return {"success": True, "data": await service.estimate(request.iac_content, request.provider)}


@router.post("/infracost/compare")
async def compare_infrastructure_cost(request: InfracostCompareRequest, current_user: Dict = Depends(get_current_user)):
    from app.services.infracost_service import get_infracost_service
    service = get_infracost_service()
    return {"success": True, "data": await service.compare(request.current_iac, request.proposed_iac, request.provider)}


@router.get("/infracost/policies")
async def get_infracost_policies(current_user: Dict = Depends(get_current_user)):
    from app.services.infracost_service import get_infracost_service
    service = get_infracost_service()
    return {"success": True, "data": await service.policies()}


@router.post("/infracost/upload")
async def upload_infrastructure_project(
    file: UploadFile = File(...),
    assumptions_json: Optional[str] = Form(None),
    report_template: Optional[UploadFile] = File(None),
    current_user: Dict = Depends(get_current_user),
):
    from app.services.infracost_service import get_infracost_service

    assumptions = json.loads(assumptions_json) if assumptions_json else {}
    service = get_infracost_service()
    analysis = await service.analyze_upload(
        filename=file.filename or "upload.zip",
        file_bytes=await file.read(),
        assumptions=assumptions,
        template_bytes=await report_template.read() if report_template else None,
        template_filename=report_template.filename if report_template else None,
    )
    return {"success": True, "data": analysis}


@router.post("/infracost/upload-sessions")
async def create_infrastructure_upload_session(
    request: InfracostUploadSessionRequest,
    current_user: Dict = Depends(get_current_user),
):
    from app.services.infracost_service import get_infracost_service

    try:
        service = get_infracost_service()
        data = await service.create_upload_session(
            filename=request.filename,
            assumptions=request.assumptions,
            template_filename=request.template_filename,
            project_content_type=request.project_content_type,
            template_content_type=request.template_content_type,
        )
        return {"success": True, "data": data}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))


@router.post("/infracost/upload-sessions/{job_id}/complete")
async def complete_infrastructure_upload_session(job_id: str, current_user: Dict = Depends(get_current_user)):
    from app.services.infracost_service import get_infracost_service

    try:
        service = get_infracost_service()
        return {"success": True, "data": await service.start_analysis_job(job_id)}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Infrastructure analysis job not found")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/infracost/analyze-s3")
async def analyze_infrastructure_from_s3(
    request: InfracostS3AnalysisRequest,
    current_user: Dict = Depends(get_current_user),
):
    from app.services.infracost_service import get_infracost_service

    try:
        service = get_infracost_service()
        data = await service.create_analysis_job_from_s3(
            s3_url=request.s3_url,
            assumptions=request.assumptions,
            template_s3_url=request.template_s3_url,
        )
        return {"success": True, "data": data}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/infracost/upload-sessions/{job_id}")
async def get_infrastructure_upload_session(job_id: str, current_user: Dict = Depends(get_current_user)):
    from app.services.infracost_service import get_infracost_service

    try:
        service = get_infracost_service()
        return {"success": True, "data": await service.get_analysis_job(job_id)}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Infrastructure analysis job not found")


@router.get("/infracost/analysis/{analysis_id}")
async def get_infrastructure_analysis(analysis_id: str, current_user: Dict = Depends(get_current_user)):
    from app.services.infracost_service import get_infracost_service

    try:
        service = get_infracost_service()
        return {"success": True, "data": await service.get_analysis(analysis_id)}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found")


@router.post("/infracost/analysis/{analysis_id}/simulate")
async def simulate_infrastructure_cost(
    analysis_id: str,
    request: InfracostSimulationRequest,
    current_user: Dict = Depends(get_current_user),
):
    from app.services.infracost_service import get_infracost_service

    try:
        service = get_infracost_service()
        return {"success": True, "data": await service.simulate(analysis_id, request.model_dump())}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found")


@router.post("/infracost/analysis/{analysis_id}/reports")
async def generate_infrastructure_reports(analysis_id: str, current_user: Dict = Depends(get_current_user)):
    from app.services.infracost_service import get_infracost_service

    try:
        service = get_infracost_service()
        return {"success": True, "data": await service.generate_report(analysis_id)}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found")


@router.get("/infracost/analysis/{analysis_id}/reports/{fmt}")
async def download_infrastructure_report(analysis_id: str, fmt: str, current_user: Dict = Depends(get_current_user)):
    from app.services.infracost_service import get_infracost_service

    try:
        service = get_infracost_service()
        path = await service.get_report_path(analysis_id, fmt)
        media_type = {
            "csv": "text/csv",
            "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "pdf": "application/pdf",
            "svg": "image/svg+xml",
        }.get(fmt.lower())
        return FileResponse(path=str(path), filename=path.name, media_type=media_type)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
