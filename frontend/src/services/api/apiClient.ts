// frontend/src/services/api/apiClient.ts
/**
 * Singleton HTTP client for all backend communication.
 *
 * Two complementary request patterns are supported:
 *
 * 1. **SSE streaming** (`sendMessageStream`): submits a chat request, then opens a
 *    `fetch`-based SSE connection to `/chat/:id/stream` routed through CloudFront →
 *    ALB (bypassing API Gateway's 29 s response-buffering limit).  Each SSE event
 *    (`progress`, `agent_switch`, `tool_call`, `tool_result`, `content`, `complete`,
 *    `error`) is forwarded to the caller via `onEvent`.
 *
 * 2. **Poll fallback** (`sendMessage` / `pollForResult`): submits the same request and
 *    then polls `/chat/:id` every 1 s until `status === "complete"`.  Used when SSE is
 *    unavailable or when the stream terminates unexpectedly before a `complete` event.
 *
 * **401 restore flow**: when any request returns 401, the interceptor calls
 * `/auth/restore` (sends the httpOnly refresh cookie) to get a fresh idToken, updates
 * the Authorization header, and retries the original request exactly once.  Concurrent
 * 401 responses are coalesced into a single restore call via `restorePromise` to avoid
 * a token-refresh race.  If restore fails, the user is signed out and redirected to
 * `/login`.
 */

import axios, { AxiosInstance, AxiosError } from 'axios';
import { getInMemoryTokens, signOut } from '../auth/cognitoService';
import { useAccountStore } from '../../store/accountStore';
import type { ChatRequest, ChatResponse, ChatPollResponse, Account, SSEProgressEvent } from '../../types';
import type {
  AnomalyResponse,
  ComparisonResponse,
  CostAnalyticsResponse,
  CostFilterOptions,
  CostFilterState,
  DrilldownResponse,
  ForecastResponse,
  ReportJob,
} from '../../types/cost';
import type {
  AdminUser,
  AdminBootstrapResponse,
  AlertRule,
  AuditLogEntry,
  InfrastructureAnalysisJob,
  InfrastructureUploadSession,
  IacAnalysisResponse,
  IacSimulationResponse,
  InfracostComparisonResponse,
  InfracostEstimateResponse,
  MonitoringConfig,
  MonitoringIncident,
  MonitoringRun,
  MonitoringSummary,
  MonitoringWorkerStatus,
  NotificationHistoryEntry,
  PlatformSettings,
  PlatformWebhookSettings,
  SecurityInventoryResponse,
  BillingPreviewResponse,
  BillingReportJob,
  BillingSyncRun,
} from '../../types/platform';

/** Payload for the two-step account creation flow (Step 3 — finalise with AWS account ID). */
interface AccountCreateRequest {
  account_name: string;
  account_id: string;
  description?: string;
}

interface AccountRenameRequest {
  display_name: string;
}

/** Response from account creation including the persisted Account record and IAM setup instructions. */
interface AccountCreateResponse {
  success: boolean;
  message: string;
  account: Account;
  setup_instructions: any;
}

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000/api/v1';

// Stream URL routes through CloudFront → ALB to bypass API Gateway's response buffering.
// In production VITE_STREAM_BASE_URL points to the CloudFront distribution which has a
// cache behavior for api/v1/chat/*/stream that forwards to the ALB directly.
const STREAM_BASE_URL = import.meta.env.VITE_STREAM_BASE_URL || API_BASE_URL;

class APIClient {
  private client: AxiosInstance;
  // Shared promise prevents concurrent 401 restores from racing
  private restorePromise: Promise<any> | null = null;

  private getSelectedAccountId(): string {
    return useAccountStore.getState().selectedAccount?.id || 'default';
  }

  private getSelectedCostScopeAccountIds(filters: Partial<CostFilterState> = {}): string | undefined {
    const selectedAccount = useAccountStore.getState().selectedAccount;
    if (selectedAccount?.type === 'customer' && selectedAccount.account_id) {
      return selectedAccount.account_id;
    }
    return filters.accounts?.join(',');
  }

  private shouldAttachSelectedAccount(config: { url?: string | undefined }): boolean {
    const requestUrl = config.url || '';
    return !requestUrl.startsWith('/billing/');
  }

  private getDownloadFilename(contentDisposition: string | undefined, fallback: string): string {
    if (!contentDisposition) {
      return fallback;
    }
    const utf8Match = contentDisposition.match(/filename\*=UTF-8''([^;]+)/i);
    if (utf8Match?.[1]) {
      return decodeURIComponent(utf8Match[1]);
    }
    const basicMatch = contentDisposition.match(/filename="?([^"]+)"?/i);
    if (basicMatch?.[1]) {
      return basicMatch[1];
    }
    return fallback;
  }

  private triggerBrowserDownload(blob: Blob, filename: string) {
    const objectUrl = window.URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = objectUrl;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.URL.revokeObjectURL(objectUrl);
  }

  private normalizeApiError(error: AxiosError): Error {
    const responseData = error.response?.data as { detail?: string; message?: string } | undefined;
    const detail = responseData?.detail || responseData?.message;
    if (detail) {
      return new Error(detail);
    }
    if (error.code === 'ECONNABORTED') {
      return new Error('The request timed out. Please try again.');
    }
    if (!error.response) {
      return new Error('Unable to reach the backend service. Check your network connection.');
    }
    if (error.response.status === 413) {
      return new Error('The uploaded infrastructure file is too large. Keep project archives under 50 MB and report templates under 10 MB.');
    }
    if (error.response.status === 401) {
      return new Error('Your session has expired. Please sign in again.');
    }
    return new Error(`Request failed with status ${error.response.status}.`);
  }

  constructor() {
    this.client = axios.create({
      baseURL: API_BASE_URL,
      withCredentials: true, // Send httpOnly refresh cookie on every request
      timeout: 30_000,
      headers: {
        'Content-Type': 'application/json',
      },
    });

    // Request interceptor — attach in-memory idToken as Bearer
    this.client.interceptors.request.use(
      (config) => {
        const { idToken } = getInMemoryTokens();
        if (idToken) {
          config.headers.Authorization = `Bearer ${idToken}`;
        }
        if (!this.shouldAttachSelectedAccount(config)) {
          return config;
        }
        const selectedAccountId = useAccountStore.getState().selectedAccount?.id || 'default';
        const currentParams = config.params;
        if (currentParams instanceof URLSearchParams) {
          if (!currentParams.has('account_name')) {
            currentParams.set('account_name', selectedAccountId);
          }
        } else {
          config.params = {
            ...(typeof currentParams === 'object' && currentParams ? currentParams : {}),
            account_name:
              (typeof currentParams === 'object' && currentParams && 'account_name' in currentParams)
                ? (currentParams as Record<string, unknown>).account_name
                : selectedAccountId,
          };
        }
        return config;
      },
      (error) => Promise.reject(error)
    );

    // Response interceptor — on 401, attempt session restore via cookie then retry once
    this.client.interceptors.response.use(
      (response) => response,
      async (error: AxiosError) => {
        const originalRequest = error.config;

        if (error.response?.status === 401 && originalRequest && !(originalRequest as any)._retry) {
          (originalRequest as any)._retry = true;

          try {
            // Coalesce concurrent 401 restores into a single request
            if (!this.restorePromise) {
              this.restorePromise = axios.post(
                `${API_BASE_URL}/auth/restore`, {},
                { withCredentials: true }
              ).finally(() => { this.restorePromise = null; });
            }
            const restoreRes = await this.restorePromise;
            if (restoreRes.data.success && originalRequest.headers) {
              originalRequest.headers.Authorization = `Bearer ${restoreRes.data.idToken}`;
            }
            return this.client(originalRequest);
          } catch {
            signOut();
            window.location.href = '/login';
            return Promise.reject(this.normalizeApiError(error));
          }
        }

        return Promise.reject(this.normalizeApiError(error));
      }
    );
  }

  /**
   * Send a chat message using the async poll pattern.
   *
   * Submits the request (returns immediately with `request_id`), then polls
   * `/chat/:id` every 1 s until the backend reports `status === "complete"`.
   * Use this as the guaranteed-safe path when SSE is unavailable.
   *
   * @param request - Chat payload including message, account context, and flags.
   * @param onProgress - Optional callback invoked on each poll that carries a
   *   `progress` object: `{ stage, agent_hint?, message, elapsed_seconds }`.
   * @returns Resolved `ChatResponse` with `{ success, content, agent_type, workflow_triggered?, workflow_id? }`.
   */
  async sendMessage(
    request: ChatRequest,
    onProgress?: (progress: ChatPollResponse['progress']) => void
  ): Promise<ChatResponse> {
    // Step 1: Submit request (returns instantly with request_id)
    const submitRes = await this.client.post('/chat', {
      message: request.message,
      account_name: request.account_name || this.getSelectedAccountId(),
      workflow_enabled: request.workflow_enabled,
      full_automation: request.full_automation,
      conversation_id: request.conversation_id,
    });
    const { request_id } = submitRes.data;

    // Step 2: Poll for result every 1 second (reduced from 2s)
    const MAX_POLL_TIME = 300_000; // 5 minutes max
    const POLL_INTERVAL = 1000; // 1 second (reduced from 2s for faster perceived response)
    const startTime = Date.now();
    let consecutiveErrors = 0;
    const MAX_CONSECUTIVE_ERRORS = 3;

    while (Date.now() - startTime < MAX_POLL_TIME) {
      await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL));

      try {
        const pollRes = await this.client.get(`/chat/${request_id}`);
        const data = pollRes.data as ChatPollResponse;
        
        // Reset error counter on successful poll
        consecutiveErrors = 0;

        // Emit progress to UI
        if (onProgress && data.progress) {
          onProgress(data.progress);
        }

        // Check if complete
        if (data.status === 'complete' && data.result) {
          return data.result;
        }

        // Check if error
        if (data.status === 'error') {
          throw new Error(data.result?.content || 'Chat processing failed');
        }
      } catch (error: any) {
        // Handle transient 504 Gateway Timeouts gracefully
        if (error.response?.status === 504 || error.code === 'ECONNABORTED') {
          consecutiveErrors++;
          console.warn(`Poll attempt failed (${consecutiveErrors}/${MAX_CONSECUTIVE_ERRORS}): ${error.message}`);
          
          if (consecutiveErrors >= MAX_CONSECUTIVE_ERRORS) {
            throw new Error('Backend is not responding - please try again later');
          }
          continue;
        }
        
        throw error;
      }
    }

    throw new Error('Request timed out after 5 minutes');
  }

  /**
   * Send a chat message with SSE streaming for real-time progress.
   *
   * Uses `fetch()` + `ReadableStream` instead of `EventSource` because the
   * native `EventSource` API does not support custom request headers, which are
   * required here to pass the JWT Bearer token.
   *
   * The SSE stream URL is routed through CloudFront → ALB to bypass API
   * Gateway's 29 s response-buffering limit (see `STREAM_BASE_URL`).
   *
   * Falls back to `pollForResult()` if the stream connection fails or terminates
   * without a `complete` event.  If polling also fails, both error messages are
   * surfaced together so the caller can diagnose which layer broke.
   *
   * @param request - Chat payload including message, account context, and flags.
   * @param onEvent - Callback invoked for every parsed SSE event.  Event types:
   *   `progress` | `agent_switch` | `tool_call` | `tool_result` | `content` |
   *   `complete` | `error`.
   * @returns Resolved `ChatResponse` once a `complete` event is received (or poll succeeds).
   */
  async sendMessageStream(
    request: ChatRequest,
    onEvent: (event: SSEProgressEvent) => void
  ): Promise<ChatResponse> {
    // Step 1: Submit request (returns instantly with request_id)
    const submitRes = await this.client.post('/chat', {
      message: request.message,
      account_name: request.account_name || this.getSelectedAccountId(),
      workflow_enabled: request.workflow_enabled,
      full_automation: request.full_automation,
      conversation_id: request.conversation_id,
    });
    const { request_id } = submitRes.data;

    // Step 2: Connect to SSE stream
    const { idToken } = getInMemoryTokens();
    if (!idToken) {
      // No token — fall back to poll
      return this.sendMessage(request);
    }

    const streamUrl = `${STREAM_BASE_URL}/chat/${request_id}/stream`;

    try {
      const response = await fetch(streamUrl, {
        method: 'GET',
        credentials: 'include', // send httpOnly cookie
        headers: {
          'Authorization': `Bearer ${idToken}`,
          'Accept': 'text/event-stream',
          'Cache-Control': 'no-cache',
        },
      });

      if (!response.ok || !response.body) {
        console.warn('SSE stream unavailable, falling back to poll');
        return this.pollForResult(request_id, onEvent);
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let pendingContentText = '';
      let pendingContentAgent = '';
      let pendingContentReasoning = false;
      let lastContentFlush = 0;
      // IMPORTANT: currentEvent/currentData must be OUTSIDE the while loop
      // so they persist across chunk boundaries when SSE events span multiple chunks
      let currentEvent = '';
      let currentData = '';

      const flushPendingContent = (force = false) => {
        if (!pendingContentText) {
          return;
        }
        const now = Date.now();
        if (!force && now - lastContentFlush < 90) {
          return;
        }
        onEvent({
          event: 'content',
          data: {
            text: pendingContentText,
            agent_type: pendingContentAgent,
            is_reasoning: pendingContentReasoning,
          } as SSEProgressEvent['data'],
          request_id,
        });
        pendingContentText = '';
        lastContentFlush = now;
      };

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        
        // Parse SSE lines from buffer
        const lines = buffer.split('\n');
        buffer = lines.pop() || ''; // Keep incomplete last line in buffer

        for (const line of lines) {
          if (line.startsWith('event: ')) {
            currentEvent = line.slice(7).trim();
          } else if (line.startsWith('data: ')) {
            currentData = line.slice(6).trim();
          } else if (line === '' && currentEvent && currentData) {
            // Complete SSE event — parse and dispatch
            let parsedData: any;
            try {
              parsedData = JSON.parse(currentData);
            } catch {
              console.warn('Failed to parse SSE event data:', currentData);
              currentEvent = '';
              currentData = '';
              continue;
            }

            const sseEvent: SSEProgressEvent = {
              event: currentEvent as SSEProgressEvent['event'],
              data: parsedData,
              request_id,
            };

            if (currentEvent === 'content') {
              pendingContentText += parsedData.text || parsedData.chunk || parsedData.content || '';
              pendingContentAgent = parsedData.agent_type || pendingContentAgent;
              pendingContentReasoning = parsedData.is_reasoning === true;
              flushPendingContent();
            } else {
              flushPendingContent(true);
              onEvent(sseEvent);
            }

            // Return on complete event
            if (currentEvent === 'complete' && parsedData.result) {
              flushPendingContent(true);
              reader.cancel();
              return parsedData.result as ChatResponse;
            }

            // Throw on error event (must be outside try/catch to propagate correctly)
            if (currentEvent === 'error') {
              flushPendingContent(true);
              reader.cancel();
              throw new Error(parsedData.message || 'Stream error');
            }

            currentEvent = '';
            currentData = '';
          }
        }
      }

      // Flush any pending event that wasn't followed by a blank line
      if (currentEvent && currentData) {
        try {
          const parsedData = JSON.parse(currentData);
          const sseEvent: SSEProgressEvent = {
            event: currentEvent as SSEProgressEvent['event'],
            data: parsedData,
            request_id,
          };
          if (currentEvent === 'content') {
            pendingContentText += parsedData.text || parsedData.chunk || parsedData.content || '';
            pendingContentAgent = parsedData.agent_type || pendingContentAgent;
            pendingContentReasoning = parsedData.is_reasoning === true;
            flushPendingContent(true);
          } else {
            flushPendingContent(true);
            onEvent(sseEvent);
          }
          if (currentEvent === 'complete' && parsedData.result) {
            return parsedData.result as ChatResponse;
          }
        } catch {
          // ignore parse error on trailing event
        }
      }

      // Stream ended without complete event — fall back to poll
      flushPendingContent(true);
      return this.pollForResult(request_id, onEvent);

    } catch (streamError: any) {
      console.warn('SSE streaming failed, falling back to poll:', streamError.message);
      try {
        return await this.pollForResult(request_id, onEvent);
      } catch (pollError: any) {
        throw new Error(`Streaming failed (${streamError.message}) and polling also failed (${pollError.message})`);
      }
    }
  }

  /**
   * Poll `/chat/:id` until the request completes (SSE fallback).
   *
   * Emits synthetic `progress` and `agent_switch` SSE events through `onEvent`
   * so the streaming indicator in the UI stays active even when the real SSE
   * stream is unavailable.  Silently retries on transient 504 / connection errors.
   *
   * @param requestId - The `request_id` returned by the initial POST to `/chat`.
   * @param onEvent - Optional SSE-shaped event callback (same signature as `sendMessageStream`).
   * @returns Resolved `ChatResponse` when `status === "complete"`.
   */
  private async pollForResult(
    requestId: string,
    onEvent?: (event: SSEProgressEvent) => void
  ): Promise<ChatResponse> {
    const MAX_POLL_TIME = 300_000;
    const POLL_INTERVAL = 1000;
    const startTime = Date.now();
    let lastStage = '';

    while (Date.now() - startTime < MAX_POLL_TIME) {
      await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL));
      try {
        const pollRes = await this.client.get(`/chat/${requestId}`);
        const data = pollRes.data as ChatPollResponse;

        // Emit progress update if stage changed
        if (onEvent && data.progress) {
          const stage = data.progress.stage || '';
          const message = data.progress.message || '';
          if (stage !== lastStage && message) {
            lastStage = stage;
            onEvent({
              event: 'progress',
              data: { stage, message },
              request_id: requestId,
            });
          }
        }

        if (data.status === 'complete' && data.result) {
          // Emit agent_switch on completion so badge shows correct agent
          if (onEvent && data.result.agent_type) {
            onEvent({
              event: 'agent_switch',
              data: { to_agent: data.result.agent_type },
              request_id: requestId,
            });
          }
          return data.result;
        }
        if (data.status === 'error') throw new Error(data.result?.content || 'Chat failed');
      } catch (error: any) {
        if (error.response?.status === 504 || error.code === 'ECONNABORTED') continue;
        throw error;
      }
    }
    throw new Error('Request timed out after 5 minutes');
  }

  /**
   * Load chat history from AgentCore Memory.
   *
   * Called on page load to restore the previous session so the user sees
   * continuity across refreshes.  AgentCore scopes LTM to account and STM to
   * the active `conversation_id`.
   *
   * @param k - Maximum number of messages to return (default 10).
   * @param conversationId - Restrict history to a specific conversation session.
   * @returns Array of messages ordered oldest-first, each with `{ id, sender, content, agentType?, timestamp }`.
   */
  async getChatHistory(k = 10, conversationId?: string): Promise<Array<{
    id: string;
    sender: 'user' | 'agent';
    content: string;
    agentType?: string | null;
    timestamp: string;
  }>> {
    const response = await this.client.get('/chat/history', {
      params: {
        k,
        conversation_id: conversationId,
        account_name: this.getSelectedAccountId(),
      },
    });
    return response.data.messages || [];
  }

  /**
   * Get current user info
   */
  async getUserInfo() {
    const response = await this.client.get('/me');
    return response.data;
  }

  /**
   * Get MSP principal ARN and account ID
   * Used for populating AWS CLI commands with actual MSP ARN
   */
  async getMspPrincipal(): Promise<{ success: boolean; principal_arn: string; account_id: string }> {
    const response = await this.client.get('/msp-principal');
    return response.data;
  }

  /**
   * Get available accounts
   */
  async getAccounts(): Promise<Account[]> {
    const response = await this.client.get<{ accounts: Account[] }>('/accounts');
    return response.data.accounts;
  }

  /**
   * Prepare account (Step 1→2) - generates external_id and role_name
   */
  async prepareAccount(accountName: string): Promise<{
    success: boolean;
    existing: boolean;
    account_name: string;
    role_name: string;
    external_id: string;
    msp_principal_arn: string;
    account_id?: string;
  }> {
    const response = await this.client.post('/accounts/prepare', {
      account_name: accountName
    });
    return response.data;
  }

  /**
   * Create new customer account (Step 3) - completes prepared account with account_id
   */
  async createAccount(request: AccountCreateRequest): Promise<AccountCreateResponse> {
    const response = await this.client.post<AccountCreateResponse>('/accounts', {
      account_name: request.account_name,
      account_id: request.account_id,
      description: request.description
    });
    return response.data;
  }

  /**
   * Delete customer account
   */
  async deleteAccount(accountName: string): Promise<{ success: boolean; message: string }> {
    const response = await this.client.delete(`/accounts/${encodeURIComponent(accountName)}`);
    return response.data;
  }

  /**
   * Update customer-facing account display name without changing internal IAM keying.
   */
  async updateAccountDisplayName(accountName: string, request: AccountRenameRequest): Promise<{ success: boolean; message: string; account: Account }> {
    const response = await this.client.put(`/accounts/${encodeURIComponent(accountName)}`, request);
    return response.data;
  }

  /**
   * Refresh account tokens
   */
  async refreshAccount(accountName: string): Promise<{ success: boolean; message: string; access_test?: any }> {
    const response = await this.client.put(`/accounts/${encodeURIComponent(accountName)}/refresh`);
    return response.data;
  }

  /**
   * Refresh ALL account tokens
   */
  async refreshAllAccounts(): Promise<{ 
    success: boolean; 
    refreshed: number; 
    failed: number; 
    message: string;
    results?: Array<{
      account: string;
      status: string;
      message: string;
      error?: string;
    }>;
  }> {
    const response = await this.client.post('/accounts/refresh-all');
    return response.data;
  }

  /**
   * Switch to different account context
   */
  async switchAccount(accountName: string): Promise<{ success: boolean; message: string; account_context?: string }> {
    const response = await this.client.post(`/accounts/${encodeURIComponent(accountName)}/switch`);
    return response.data;
  }

  /**
   * Health check (protected endpoint)
   */
  async healthCheck() {
    const response = await this.client.get('/health/protected');
    return response.data;
  }

  /**
   * Get AWS Health event summary
   */
  async getHealthSummary(): Promise<any> {
    const response = await this.client.get('/health/summary');
    return response.data;
  }

  /**
   * Get active AWS service outages
   */
  async getHealthOutages(): Promise<any> {
    const response = await this.client.get('/health/outages');
    return response.data;
  }

  /**
   * Get scheduled AWS maintenance
   */
  async getHealthScheduled(): Promise<any> {
    const response = await this.client.get('/health/scheduled');
    return response.data;
  }

  /**
   * Get AWS account notifications
   */
  async getHealthNotifications(): Promise<any> {
    const response = await this.client.get('/health/notifications');
    return response.data;
  }

  async getSecurityInventory(forceRefresh = false): Promise<SecurityInventoryResponse> {
    const response = await this.client.get('/security/inventory', {
      params: {
        account_name: this.getSelectedAccountId(),
        force_refresh: forceRefresh,
      },
    });
    return response.data.data;
  }

  /**
   * Get pending workflow approvals
   */
  async getPendingWorkflows(): Promise<any> {
    const response = await this.client.get('/workflows/pending');
    return response.data;
  }

  /**
   * Approve a workflow step using the async poll pattern to prevent API Gateway timeout.
   *
   * Submits approval immediately (returns `request_id`), then delegates to
   * `pollWorkflowStep` which tails `streaming_events` from the chat poll endpoint
   * so `onStepProgress` receives incremental step updates in real time.
   *
   * @param workflowId - The workflow to approve.
   * @param stepType - Step identifier, e.g. `"full_auto"`, `"jira"`, `"remediation"`.
   * @param onStepProgress - Optional callback invoked for each new `workflow_step` event
   *   arriving from `streaming_events`; useful for live-updating `fullAutoStatus` in the store.
   * @returns Final result object from the backend once all steps complete.
   */
  async approveWorkflowStep(workflowId: string, stepType: string, onStepProgress?: (step: any) => void): Promise<any> {
    // Step 1: Submit approval (returns instantly with request_id)
    const submitRes = await this.client.post(`/workflows/${workflowId}/approve/${stepType}`);
    const { request_id } = submitRes.data;

    // Step 2: Poll for result using same endpoint as chat
    return this.pollWorkflowStep(request_id, onStepProgress);
  }

  /**
   * Poll for workflow step result (reuses chat polling endpoint)
   */
  private async pollWorkflowStep(requestId: string, onStepProgress?: (step: any) => void): Promise<any> {
    const MAX_POLL_TIME = 300_000; // 5 minutes max
    const POLL_INTERVAL = 2000; // 2 seconds
    const startTime = Date.now();
    let lastSeenSteps = 0;

    while (Date.now() - startTime < MAX_POLL_TIME) {
      await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL));

      try {
        const pollRes = await this.client.get(`/chat/${requestId}`, {
          params: { include_streaming_events: true },
        });
        const data = pollRes.data;

        // Emit incremental step progress events
        const events = data.streaming_events || [];
        if (onStepProgress && events.length > lastSeenSteps) {
          for (const evt of events.slice(lastSeenSteps)) {
            if (evt.data?.type === 'workflow_step') {
              onStepProgress(evt.data);
            }
          }
          lastSeenSteps = events.length;
        }

        // Check if complete
        if (data.status === 'complete' && data.result) {
          return data.result;
        }

        // Check if error
        if (data.status === 'error') {
          throw new Error(data.result?.content || 'Workflow step failed');
        }
      } catch (error: any) {
        // Handle transient errors gracefully
        if (error.response?.status === 504 || error.code === 'ECONNABORTED') {
          console.warn(`Poll attempt failed: ${error.message}`);
          continue;
        }
        throw error;
      }
    }

    throw new Error('Workflow step timed out after 5 minutes');
  }

  /**
   * Reject workflow step
   */
  async rejectWorkflowStep(workflowId: string, stepType: string): Promise<any> {
    const response = await this.client.post(`/workflows/${workflowId}/reject/${stepType}`);
    return response.data;
  }

  /**
   * Get workflow status
   */
  async getWorkflowStatus(workflowId: string): Promise<any> {
    const response = await this.client.get(`/workflows/${workflowId}/status`);
    return response.data;
  }

  /**
   * Execute full workflow automation (async pattern)
   */
  async executeFullAutomation(workflowId: string): Promise<any> {
    const response = await this.client.post(`/workflows/${workflowId}/automate`);
    return response.data;
  }

  /**
   * Get automation progress
   */
  async getAutomationProgress(workflowId: string): Promise<any> {
    const response = await this.client.get(`/workflows/${workflowId}/progress`);
    return response.data;
  }

  private buildCostParams(filters: Partial<CostFilterState> = {}) {
    const startDate = filters.startDate?.trim();
    const endDate = filters.endDate?.trim();
    const normalizedStart = startDate && endDate && startDate > endDate ? endDate : startDate;
    const normalizedEnd = startDate && endDate && startDate > endDate ? startDate : endDate;
    return {
      account_name: this.getSelectedAccountId(),
      start_date: normalizedStart,
      end_date: normalizedEnd,
      accounts: this.getSelectedCostScopeAccountIds(filters),
      regions: filters.regions?.join(','),
      services: filters.services?.join(','),
      usage_types: filters.usageTypes?.join(','),
      record_types: filters.recordTypes?.join(','),
      project: filters.project?.join(','),
      environment: filters.environment?.join(','),
      ownership: filters.ownership?.join(','),
      type: filters.type?.join(','),
      team: filters.team?.join(','),
      cost_center: filters.costCenter?.join(','),
      severity: filters.severity,
    };
  }

  async getCostAnalytics(filters: CostFilterState): Promise<CostAnalyticsResponse> {
    const response = await this.client.get('/costs/analytics', { params: this.buildCostParams(filters) });
    return response.data.data;
  }

  async getCostFilterOptions(startDate?: string, endDate?: string): Promise<CostFilterOptions> {
    const normalizedStart = startDate && endDate && startDate > endDate ? endDate : startDate;
    const normalizedEnd = startDate && endDate && startDate > endDate ? startDate : endDate;
    const response = await this.client.get('/costs/filters', {
      params: {
        account_name: this.getSelectedAccountId(),
        accounts: this.getSelectedCostScopeAccountIds(),
        start_date: normalizedStart,
        end_date: normalizedEnd,
      },
    });
    return response.data.data;
  }

  async getCostForecast(filters: CostFilterState, horizonDays: number, groupBy?: string): Promise<ForecastResponse> {
    const response = await this.client.get('/costs/forecast', {
      params: {
        ...this.buildCostParams(filters),
        horizon_days: horizonDays,
        group_by: groupBy,
      },
    });
    return response.data.data;
  }

  async getCostAnomalies(filters: CostFilterState): Promise<AnomalyResponse> {
    const response = await this.client.get('/costs/anomalies', { params: this.buildCostParams(filters) });
    return response.data.data;
  }

  async getCostComparison(filters: CostFilterState, compareBy: string): Promise<ComparisonResponse> {
    const response = await this.client.get('/costs/comparison', {
      params: { ...this.buildCostParams(filters), compare_by: compareBy },
    });
    return response.data.data;
  }

  async getCostDrilldown(filters: CostFilterState, path: string[]): Promise<DrilldownResponse> {
    const response = await this.client.get('/costs/drilldown', {
      params: { ...this.buildCostParams(filters), path: path.join(',') },
    });
    return response.data.data;
  }

  async generateReport(payload: {
    report_name: string;
    report_type: string;
    output_format: string;
    filters: Partial<CostFilterState>;
    schedule?: Record<string, unknown>;
    delivery?: Record<string, unknown>;
  }): Promise<ReportJob> {
    const response = await this.client.post('/reports/generate', {
      ...payload,
      filters: this.buildCostParams(payload.filters),
    });
    return response.data.data;
  }

  async getReportHistory(): Promise<ReportJob[]> {
    const response = await this.client.get('/reports/history');
    return response.data.data.reports;
  }

  async getReport(reportId: string): Promise<ReportJob> {
    const response = await this.client.get(`/reports/${reportId}`);
    return response.data.data;
  }

  getReportDownloadUrl(reportId: string): string {
    return `${API_BASE_URL}/reports/${reportId}/download`;
  }

  async getBillingPreview(params: {
    start_date?: string;
    end_date?: string;
    accounts?: string[];
    services?: string[];
    sync_missing?: boolean;
  }): Promise<BillingPreviewResponse> {
    const response = await this.client.get('/billing/preview', {
      params: {
        start_date: params.start_date,
        end_date: params.end_date,
        accounts: params.accounts?.join(','),
        services: params.services?.join(','),
        sync_missing: params.sync_missing ?? true,
      },
    });
    return response.data.data;
  }

  async runDailyBillingSync(params: {
    run_date?: string;
    force?: boolean;
    accounts?: string[];
    services?: string[];
  }): Promise<BillingSyncRun> {
    const response = await this.client.post('/billing/sync/daily', null, {
      params: {
        run_date: params.run_date,
        force: params.force ?? false,
        accounts: params.accounts?.join(','),
        services: params.services?.join(','),
      },
    });
    return response.data.data;
  }

  async generateBillingReport(payload: {
    report_name: string;
    output_format: string;
    start_date?: string;
    end_date?: string;
    accounts?: string[];
    services?: string[];
    schedule?: Record<string, unknown>;
    delivery?: Record<string, unknown>;
  }): Promise<BillingReportJob> {
    const response = await this.client.post('/billing/reports/generate', payload);
    const job = response.data.data as BillingReportJob;
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('billing-report-job-queued', { detail: job }));
    }
    return job;
  }

  async getBillingReportHistory(): Promise<BillingReportJob[]> {
    const response = await this.client.get('/billing/reports/history');
    return response.data.data.reports;
  }

  async downloadBillingReport(reportId: string, fallbackName = 'billing-report.xlsx'): Promise<void> {
    const response = await this.client.get(`/billing/reports/${reportId}/download`, {
      responseType: 'blob',
    });
    const filename = this.getDownloadFilename(response.headers['content-disposition'], fallbackName);
    this.triggerBrowserDownload(response.data, filename);
  }

  getBillingReportDownloadUrl(reportId: string): string {
    return `${API_BASE_URL}/billing/reports/${reportId}/download`;
  }

  async getBillingSchedules(): Promise<Record<string, string>> {
    const response = await this.client.get('/billing/schedules');
    return response.data.data;
  }

  async updateBillingSchedules(payload: Record<string, string>): Promise<Record<string, string>> {
    const response = await this.client.put('/billing/schedules', payload);
    return response.data.data;
  }

  async getAdminUsers(): Promise<AdminUser[]> {
    const response = await this.client.get('/admin/users');
    return response.data.data;
  }

  async createAdminUser(payload: { name: string; email: string; role: string }): Promise<AdminUser> {
    const response = await this.client.post('/admin/users', payload);
    return response.data.data;
  }

  async updateAdminUser(userId: string, payload: Partial<AdminUser>): Promise<AdminUser> {
    const response = await this.client.put(`/admin/users/${userId}`, payload);
    return response.data.data;
  }

  async deleteAdminUser(userId: string): Promise<void> {
    await this.client.delete(`/admin/users/${userId}`);
  }

  async getWebhookSettings(): Promise<PlatformWebhookSettings> {
    const response = await this.client.get('/settings/webhooks');
    return response.data.data;
  }

  async configureWebhooks(payload: Partial<PlatformWebhookSettings>): Promise<PlatformWebhookSettings> {
    const response = await this.client.post('/settings/webhooks/configure', payload);
    return response.data.data;
  }

  async getPlatformSettings(): Promise<PlatformSettings> {
    const response = await this.client.get('/settings');
    return response.data.data;
  }

  async getAdminBootstrap(): Promise<AdminBootstrapResponse> {
    const response = await this.client.get('/admin/bootstrap');
    return response.data.data;
  }

  async updatePlatformSettings(payload: Partial<PlatformSettings>): Promise<PlatformSettings> {
    const response = await this.client.put('/settings', payload);
    return response.data.data;
  }

  async getAuditLogs(): Promise<AuditLogEntry[]> {
    const response = await this.client.get('/admin/audit-logs');
    return response.data.data;
  }

  async estimateInfracost(payload: { iac_content: string; provider: string }): Promise<InfracostEstimateResponse> {
    const response = await this.client.post('/infracost/estimate', payload);
    return response.data.data;
  }

  async compareInfracost(payload: { current_iac: string; proposed_iac: string; provider: string }): Promise<InfracostComparisonResponse> {
    const response = await this.client.post('/infracost/compare', payload);
    return response.data.data;
  }

  async getInfracostPolicies(): Promise<Array<{ name: string; rule: string; threshold: number; action: string }>> {
    const response = await this.client.get('/infracost/policies');
    return response.data.data;
  }

  async createInfrastructureUploadSession(payload: {
    filename: string;
    templateFilename?: string | null;
    assumptions?: Record<string, unknown>;
    projectContentType?: string;
    templateContentType?: string;
  }): Promise<InfrastructureUploadSession> {
    const response = await this.client.post('/infracost/upload-sessions', {
      filename: payload.filename,
      template_filename: payload.templateFilename,
      assumptions: payload.assumptions || {},
      project_content_type: payload.projectContentType,
      template_content_type: payload.templateContentType,
    });
    return response.data.data;
  }

  async completeInfrastructureUpload(jobId: string): Promise<InfrastructureAnalysisJob> {
    const response = await this.client.post(`/infracost/upload-sessions/${jobId}/complete`);
    return response.data.data;
  }

  async getInfrastructureAnalysisJob(jobId: string): Promise<InfrastructureAnalysisJob> {
    const response = await this.client.get(`/infracost/upload-sessions/${jobId}`);
    return response.data.data;
  }

  async startInfrastructureAnalysisFromS3(payload: {
    s3Url: string;
    templateS3Url?: string | null;
    assumptions?: Record<string, unknown>;
  }): Promise<InfrastructureAnalysisJob> {
    const response = await this.client.post('/infracost/analyze-s3', {
      s3_url: payload.s3Url,
      template_s3_url: payload.templateS3Url || null,
      assumptions: payload.assumptions || {},
    });
    return response.data.data;
  }

  private async uploadFileToPresignedUrl(
    target: InfrastructureUploadSession['project_upload'],
    file: File,
    onUploadProgress?: (progress: number) => void,
  ): Promise<void> {
    await axios.put(target.url, file, {
      headers: target.headers,
      onUploadProgress: (event) => {
        if (!event.total || !onUploadProgress) return;
        onUploadProgress(Math.round((event.loaded / event.total) * 100));
      },
    });
  }

  private async waitForInfrastructureAnalysisJob(
    jobId: string,
    onUploadProgress?: (progress: number) => void,
  ): Promise<InfrastructureAnalysisJob> {
    const pollStartedAt = Date.now();
    const timeoutMs = 10 * 60 * 1000;

    while (Date.now() - pollStartedAt < timeoutMs) {
      const job = await this.getInfrastructureAnalysisJob(jobId);
      if (onUploadProgress) {
        onUploadProgress(Math.max(0, Math.min(100, Math.round(job.progress || 0))));
      }
      if (job.status === 'completed') {
        return job;
      }
      if (job.status === 'failed') {
        throw new Error(job.error || job.message || 'Infrastructure analysis failed.');
      }
      await new Promise((resolve) => setTimeout(resolve, 2000));
    }

    throw new Error('Infrastructure analysis timed out. Please try again.');
  }

  async uploadInfrastructureProject(
    payload: {
      file: File;
      templateFile?: File | null;
      assumptions?: Record<string, unknown>;
    },
    onUploadProgress?: (progress: number) => void,
  ): Promise<IacAnalysisResponse> {
    const session = await this.createInfrastructureUploadSession({
      filename: payload.file.name,
      templateFilename: payload.templateFile?.name || null,
      assumptions: payload.assumptions,
      projectContentType: payload.file.type || 'application/octet-stream',
      templateContentType: payload.templateFile?.type || 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    });

    if (payload.file.size > session.max_project_bytes) {
      throw new Error(`The selected project archive is too large. Keep it under ${Math.round(session.max_project_bytes / (1024 * 1024))} MB.`);
    }
    if (payload.templateFile && payload.templateFile.size > session.max_template_bytes) {
      throw new Error(`The selected Excel template is too large. Keep it under ${Math.round(session.max_template_bytes / (1024 * 1024))} MB.`);
    }

    await this.uploadFileToPresignedUrl(session.project_upload, payload.file, (progress) => {
      if (onUploadProgress) {
        onUploadProgress(Math.min(progress, 90));
      }
    });

    if (payload.templateFile && session.template_upload) {
      await this.uploadFileToPresignedUrl(session.template_upload, payload.templateFile);
    }

    if (onUploadProgress) {
      onUploadProgress(95);
    }

    await this.completeInfrastructureUpload(session.job_id);
    await this.waitForInfrastructureAnalysisJob(session.job_id, onUploadProgress);
    return this.getInfrastructureAnalysis(session.analysis_id);
  }

  async analyzeInfrastructureFromS3(
    payload: {
      s3Url: string;
      templateS3Url?: string | null;
      assumptions?: Record<string, unknown>;
    },
    onProgress?: (progress: number) => void,
  ): Promise<IacAnalysisResponse> {
    const job = await this.startInfrastructureAnalysisFromS3(payload);
    if (onProgress) {
      onProgress(Math.max(5, Math.round(job.progress || 5)));
    }
    await this.waitForInfrastructureAnalysisJob(job.job_id, onProgress);
    return this.getInfrastructureAnalysis(job.analysis_id);
  }

  async getInfrastructureAnalysis(analysisId: string): Promise<IacAnalysisResponse> {
    const response = await this.client.get(`/infracost/analysis/${analysisId}`);
    return response.data.data;
  }

  async simulateInfrastructureAnalysis(
    analysisId: string,
    payload: {
      service?: string;
      scale_multiplier?: number;
      rds_multi_az?: boolean;
      traffic_growth_multiplier?: number;
    },
  ): Promise<IacSimulationResponse> {
    const response = await this.client.post(`/infracost/analysis/${analysisId}/simulate`, payload);
    return response.data.data;
  }

  async generateInfrastructureReports(analysisId: string): Promise<Record<string, string>> {
    const response = await this.client.post(`/infracost/analysis/${analysisId}/reports`);
    return response.data.data;
  }

  getInfrastructureReportDownloadUrl(analysisId: string, format: 'csv' | 'xlsx' | 'pdf' | 'svg'): string {
    return `${API_BASE_URL}/infracost/analysis/${analysisId}/reports/${format}`;
  }

  async getAlerts(params?: { start_date?: string; end_date?: string; severity?: string }) {
    const response = await this.client.get('/alerts', { params });
    return response.data.data;
  }

  async getMonitoringConfig(): Promise<MonitoringConfig> {
    const response = await this.client.get('/monitoring/config');
    return response.data.data;
  }

  async updateMonitoringConfig(payload: Partial<MonitoringConfig>): Promise<MonitoringConfig> {
    const response = await this.client.put('/monitoring/config', payload);
    return response.data.data;
  }

  async getMonitoringSummary(): Promise<MonitoringSummary> {
    const response = await this.client.get('/monitoring/summary');
    return response.data.data;
  }

  async getMonitoringIncidents(params?: { status?: 'active' | 'resolved'; limit?: number }): Promise<MonitoringIncident[]> {
    const response = await this.client.get('/monitoring/incidents', { params });
    return response.data.data;
  }

  async getMonitoringRuns(limit = 50): Promise<MonitoringRun[]> {
    const response = await this.client.get('/monitoring/runs', { params: { limit } });
    return response.data.data;
  }

  async getMonitoringWorkerStatus(): Promise<MonitoringWorkerStatus> {
    const response = await this.client.get('/monitoring/worker-status');
    return response.data.data;
  }

  async runMonitoringEvaluation(accounts?: string[]) {
    const response = await this.client.post('/monitoring/evaluate', accounts ? { accounts } : {});
    return response.data.data;
  }

  async evaluateAlerts(params?: { start_date?: string; end_date?: string; severity?: string }) {
    const response = await this.client.post('/alerts/evaluate', undefined, { params });
    return response.data.data;
  }

  async getAlertRules(): Promise<AlertRule[]> {
    const response = await this.client.get('/alert-rules');
    return response.data.data;
  }

  async createAlertRule(payload: { name: string; type: string; threshold?: number; severity?: string; channels: string[]; enabled: boolean }): Promise<AlertRule> {
    const response = await this.client.post('/alert-rules', payload);
    return response.data.data;
  }

  async deleteAlertRule(ruleId: string): Promise<void> {
    await this.client.delete(`/alert-rules/${ruleId}`);
  }

  async testNotification(payload: {
    channel: string;
    title?: string;
    message?: string;
    webhook_url?: string;
    channel_name?: string;
    email?: string;
  }) {
    const response = await this.client.post('/notifications/test', payload);
    return response.data.data;
  }

  async getNotificationHistory(): Promise<NotificationHistoryEntry[]> {
    const response = await this.client.get('/notifications/history');
    return response.data.data;
  }
}

// Export singleton instance
export const apiClient = new APIClient();
