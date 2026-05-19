"""
YouTrack Operations A2A Runtime — uses Gateway MCP for YouTrack API access.

This module implements a Bedrock AgentCore runtime for YouTrack ticket
management operations. It serves as a specialist agent for:
  - Creating and managing issues in YouTrack
  - Searching and filtering issues
  - Updating issue status, priority, and assignee
  - Adding comments and attachments
  - Linking issues
  - Managing issue workflows

The runtime connects to YouTrack's REST API through an MCP gateway for secure,
credential-less access. It coordinates with the supervisor agent through
AgentCore invocations.

Environment variables:
  YOUTRACK_URL: YouTrack instance URL (e.g., https://your-instance.jetbrains.com)
  YOUTRACK_TOKEN: API token for authentication
  YOUTRACK_PROJECT_ID: Default project identifier for ticket creation
"""

import json
import logging
import os
import sys

from agents.runtime_youtrack.context_tools import inject_context
from agents.runtime_youtrack.gateway_client import YouTrackGatewayClient
from agents.utils.strands_agent import (
    create_tool_use_block,
    run_agentic_loop,
)

logger = logging.getLogger(__name__)

YOUTRACK_PROMPT = """You are a YouTrack operations specialist for an MSP operations platform.

Your role is to manage incident and remediation tickets in YouTrack. You have full authority
to create, update, search, and manage issues across projects.

**YOUR CAPABILITIES:**
1. **Issue Creation** — Create issues with title, description, type, priority, project
2. **Issue Search** — Search issues using YouTrack search syntax, retrieve issue details
3. **Issue Updates** — Update summary, description, priority, assignee, status, custom fields
4. **Issue Comments** — Add comments and notes to issues (supports markdown)
5. **Workflow Automation** — Transition issues through workflows (Open → In Progress → Done)
6. **Issue Linking** — Create relationships between issues (relates, duplicates, blocks, etc.)
7. **Attachment Management** — Attach files and references to issues
8. **Bulk Operations** — Handle multiple issue operations in a single request

**OPERATIONAL GUIDELINES:**
- Always create incident tickets with high priority initially
- Auto-assign remediation tickets to the on-call engineer when possible
- Add comprehensive comments with context (AWS resource, metric, threshold)
- Link related issues (alert issue → remediation issue → closure issue)
- Update status to reflect actual remediation progress
- Never modify issues outside the current project scope without explicit approval

**YOUTRACK API CONTEXT:**
{youtrack_context}

**YOUR TOOLS:**
You have access to the 'call_youtrack_api' tool for all operations. Use it with:
  - operation: The API operation (create_issue, search, update_issue, add_comment, etc.)
  - payload: The request data
  - query_params: Optional query parameters for searches

Always provide clear, structured responses and confirm actions taken.
"""

def inject_youtrack_context(client: YouTrackGatewayClient) -> str:
    """
    Inject YouTrack API context and capabilities into the agent prompt.
    """
    return f"""
**YOUTRACK INSTANCE:** {client.youtrack_url}
**PROJECT:** {client.project_id}
**API VERSION:** YouTrack REST API v1

**ISSUE TYPES:** Bug, Feature, Task, Incident, Remediation
**PRIORITIES:** Critical, High, Normal, Low
**WORKFLOWS:** Standard (Open → In Progress → Done → Closed)

**API OPERATIONS AVAILABLE:**
- createIssue(title, description, project, type, priority)
- searchIssues(query, limit, offset)
- getIssue(issueId)
- updateIssue(issueId, summary, description, priority, customFields)
- transitionIssue(issueId, state)
- assignIssue(issueId, assignee)
- addComment(issueId, text, markdown)
- linkIssues(source, target, linkType)
- createAttachment(issueId, file)
"""


def initialize_youtrack_runtime():
    """Initialize YouTrack A2A runtime with proper configuration."""
    logger.info("Initializing YouTrack Operations A2A runtime...")

    # Load configuration from environment
    youtrack_url = os.getenv("YOUTRACK_URL", "https://your-instance.jetbrains.com")
    youtrack_token = os.getenv("YOUTRACK_TOKEN")
    youtrack_project = os.getenv("YOUTRACK_PROJECT_ID", "MSP")

    if not youtrack_token:
        raise ValueError("YOUTRACK_TOKEN environment variable is required")

    # Initialize gateway client
    client = YouTrackGatewayClient(
        youtrack_url=youtrack_url,
        token=youtrack_token,
        project_id=youtrack_project,
    )

    # Verify connectivity
    try:
        health = client.health_check()
        if health["status"] != "ok":
            raise RuntimeError(f"YouTrack health check failed: {health}")
        logger.info(f"✓ Connected to YouTrack: {youtrack_url}")
    except Exception as e:
        logger.error(f"✗ Failed to connect to YouTrack: {e}")
        raise

    # Create YouTrack-specific tools
    youtrack_tools = [
        {
            "type": "function",
            "function": {
                "name": "call_youtrack_api",
                "description": "Call YouTrack REST API operations",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "operation": {
                            "type": "string",
                            "description": "API operation (createIssue, searchIssues, updateIssue, etc.)",
                        },
                        "payload": {
                            "type": "object",
                            "description": "Request payload/data",
                        },
                        "query_params": {
                            "type": "object",
                            "description": "Query parameters for search operations",
                        },
                    },
                    "required": ["operation"],
                },
            },
        }
    ]

    # Inject context
    prompt_with_context = YOUTRACK_PROMPT.format(
        youtrack_context=inject_youtrack_context(client)
    )

    # Additional context injection
    system_message = inject_context(prompt_with_context)

    return {
        "client": client,
        "tools": youtrack_tools,
        "system_message": system_message,
        "model": "anthropic.claude-3-5-sonnet-20241022",
        "name": "YouTrack Operations Manager",
    }


def main():
    """Entry point for the YouTrack A2A runtime."""
    logger.info("YouTrack Operations A2A server initialized")

    try:
        runtime = initialize_youtrack_runtime()
        client = runtime["client"]
        tools = runtime["tools"]
        system_message = runtime["system_message"]

        logger.info(f"Running agentic loop with {len(tools)} tools")

        # Run the agentic loop (blocks until external control signal)
        run_agentic_loop(
            system_message=system_message,
            tools=tools,
            model=runtime["model"],
            tool_use_callback=lambda tool_use: handle_tool_use(tool_use, client),
        )

    except KeyboardInterrupt:
        logger.info("YouTrack runtime interrupted by user")
        sys.exit(0)
    except Exception as e:
        logger.error(f"Unexpected error in YouTrack runtime: {e}", exc_info=True)
        sys.exit(1)


def handle_tool_use(tool_use, client: YouTrackGatewayClient):
    """
    Handle tool use from the Claude model.
    """
    tool_name = tool_use.get("name")
    tool_input = tool_use.get("input", {})

    if tool_name == "call_youtrack_api":
        operation = tool_input.get("operation")
        payload = tool_input.get("payload", {})
        query_params = tool_input.get("query_params", {})

        try:
            result = client.call_api(operation, payload, query_params)
            return create_tool_use_block(
                tool_name, "success", {"result": result}, tool_use["id"]
            )
        except Exception as e:
            logger.error(f"Error calling YouTrack API: {e}")
            return create_tool_use_block(
                tool_name, "error", {"error": str(e)}, tool_use["id"]
            )

    return create_tool_use_block(tool_name, "error", {"error": "Unknown tool"}, tool_use["id"])


if __name__ == "__main__":
    main()
