import React, { useRef, useEffect } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Button from '@cloudscape-design/components/button';
import PromptInput from '@cloudscape-design/components/prompt-input';
import { useChatStore } from '../store/chatStore';
import { useWorkflowStore } from '../store/workflowStore';
import { useAccountStore } from '../store/accountStore';
import { apiClient } from '../services/api/apiClient';
import { MessageDisplay, StreamingIndicator } from '../components/MessageDisplay';
import { NavigationPanel } from '../components/NavigationPanel';
import { SampleQuestions } from '../components/SampleQuestions';
import WorkflowPanel from '../components/WorkflowPanel';
import type { ChatMessage, SSEProgressEvent, ThinkingStep } from '../types';

// Counter for generating unique step IDs
let stepCounter = 0;
function makeStepId() {
  return `step-${++stepCounter}-${Date.now()}`;
}

const AGENT_KEYWORDS: Record<string, string[]> = {
  cost: ['cost', 'spend', 'bill', 'budget', 'pricing', 'expense', 'saving'],
  cloudwatch: ['alarm', 'cloudwatch', 'metric', 'log', 'monitor', 'performance', 'cpu', 'memory'],
  security: ['security', 'finding', 'compliance', 'vulnerability', 'securityhub'],
  advisor: ['advisor', 'best practice', 'recommendation', 'trusted', 'optimize'],
  youtrack: ['youtrack', 'ticket', 'issue', 'incident', 'task', 'bug'],
  knowledge: ['troubleshoot', 'how to', 'guide', 'kb', 'fix', 'resolve'],
};

function buildRoutingReason(message: string, agentHint: string): string {
  const msg = message.toLowerCase();
  const keywords = AGENT_KEYWORDS[agentHint] || [];
  const matched = keywords.filter((k) => msg.includes(k));
  if (matched.length > 0) return `Keywords detected: ${matched.slice(0, 4).join(', ')}`;
  return `${agentHint} domain query`;
}

function toFriendlyChatError(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error || '');
  const lower = message.toLowerCase();
  if (lower.includes('timed out')) return 'The assistant took too long to respond. Please try again.';
  if (lower.includes('401') || lower.includes('403') || lower.includes('unauthorized')) return 'Your session needs attention. Please sign in again.';
  if (lower.includes('backend is not responding') || lower.includes('streaming failed')) return 'The assistant service is temporarily unavailable right now.';
  return 'The assistant could not complete this request right now. Please try again.';
}

function getAccountContextTone(account: ReturnType<typeof useAccountStore.getState>['selectedAccount']) {
  if (!account) return 'msp';
  if (account.status === 'error' || account.status === 'expired') return 'error';
  if (account.status === 'pending' || account.status === 'inactive') return 'warning';
  return account.type === 'msp' ? 'msp' : 'customer';
}

function getAccountContextLabel(account: ReturnType<typeof useAccountStore.getState>['selectedAccount']) {
  if (!account) return 'MSP default account';
  if (account.status === 'error') return 'Account connection error';
  if (account.status === 'expired') return 'Account credentials expired';
  if (account.status === 'pending') return 'Account setup pending';
  return account.type === 'msp' ? 'MSP default account' : 'Customer account';
}

/**
 * Chat Page - AI-powered conversation interface
 */
function ChatPage() {
  const {
    messages,
    inputValue,
    isLoading,
    conversationId,
    addMessage,
    setInputValue,
    setLoading,
    setStreaming,
    setStreamingStage,
    setStreamingAgent,
    appendStreamingContent,
    clearStreaming,
    appendThinkingStep,
    setRoutingDecision,
    getAndClearThinkingData,
  } = useChatStore();
  const { smartWorkflowsEnabled, fullAutomationEnabled, setPendingWorkflowId, openWorkflowPanel, closeWorkflowPanel, isOpen: workflowPanelOpen, activeWorkflowId } = useWorkflowStore();
  const { selectedAccount } = useAccountStore();
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const accountTone = getAccountContextTone(selectedAccount);
  const accountContextLabel = getAccountContextLabel(selectedAccount);
  const suggestedPrompts = [
    'Do I have any active alarms right now?',
    'Show me the health status of my EC2 instances.',
    'Which AWS services increased in cost this month?',
    'Summarize the top security findings for the selected account.',
  ];

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages.length, isLoading]);

  const handleSendMessage = async () => {
    if (!inputValue.trim() || isLoading) return;

    const userMessage: ChatMessage = {
      id: Date.now().toString(),
      content: inputValue,
      sender: 'user',
      timestamp: new Date(),
    };

    addMessage(userMessage);
    const messageText = inputValue;
    setInputValue('');
    setLoading(true);
    setStreaming(true);
    setStreamingStage('Analyzing your request...');

    try {
      const handleSSEEvent = (event: SSEProgressEvent) => {
        switch (event.event) {
          case 'progress': {
            const msg = event.data.message || event.data.stage || '';
            setStreamingStage(msg);
            if (msg) {
              appendThinkingStep({
                id: makeStepId(),
                type: 'progress',
                message: msg,
                timestamp: Date.now(),
                status: 'success',
              });
            }
            break;
          }

          case 'agent_switch': {
            const toAgent = event.data.to_agent || '';
            const fromAgent = event.data.from_agent || 'supervisor';
            const backendReason = (event.data as any).routing_reason || '';
            const routingReason = backendReason || buildRoutingReason(messageText, toAgent);
            const switchMsg = routingReason ? `Routing to ${toAgent}: ${routingReason}` : event.data.message || `Delegating to ${toAgent}...`;
            setStreamingAgent(toAgent);
            setStreamingStage(switchMsg);

            appendThinkingStep({
              id: makeStepId(),
              type: 'agent_switch',
              message: switchMsg,
              agentName: toAgent,
              routingReason,
              timestamp: Date.now(),
              status: 'success',
            });

            setRoutingDecision({
              queryType: messageText.length > 80 ? messageText.slice(0, 80) + '...' : messageText,
              selectedAgent: toAgent,
              alternativeAgents: fromAgent !== 'supervisor' ? fromAgent : '',
              routingReason,
              timestamp: Date.now(),
            });
            break;
          }

          case 'content': {
            const content = event.data.text || event.data.chunk || '';
            if (content) {
              appendStreamingContent(content);
            }
            if (event.data.agent_type) {
              setStreamingAgent(event.data.agent_type);
            }
            break;
          }

          case 'complete': {
            const thinkingData = getAndClearThinkingData();
            const result = event.data.result;
            const finalContent = result?.content || event.data.full_response || event.data.content || '';
            const finalMessage: ChatMessage = {
              id: Date.now().toString(),
              content: finalContent,
              sender: 'agent',
              agentType: result?.agent_type || event.data.agent_type || 'assistant',
              timestamp: new Date(),
              thinkingSteps: thinkingData.steps,
              routingDecision: thinkingData.routing || undefined,
              workflowTriggered: result?.workflow_triggered,
              workflowId: result?.workflow_id || undefined,
            };

            addMessage(finalMessage);

            if (smartWorkflowsEnabled && result?.workflow_id) {
              setPendingWorkflowId(result.workflow_id);
              openWorkflowPanel(result.workflow_id, fullAutomationEnabled);
            }

            clearStreaming();
            setLoading(false);
            break;
          }

          default: {
            break;
          }
        }
      };

      await apiClient.sendMessageStream(
        {
          message: messageText,
          account_name: selectedAccount?.id || 'default',
          workflow_enabled: smartWorkflowsEnabled,
          full_automation: fullAutomationEnabled,
          conversation_id: conversationId,
        },
        handleSSEEvent
      );
    } catch (error: any) {
      console.error('Chat error:', error);
      setLoading(false);
      clearStreaming();

      const errorMessage: ChatMessage = {
        id: Date.now().toString(),
        content: toFriendlyChatError(error),
        sender: 'agent',
        timestamp: new Date(),
      };
      addMessage(errorMessage);
    }
  };

  const handlePromptPick = (prompt: string) => {
    setInputValue(prompt);
  };

  return (
    <AppLayout
      content={
        <div className="platform-page">
          <div className="platform-page__hero">
            <p className="platform-page__eyebrow">AI Operations Copilot</p>
            <h1 className="platform-page__title">Ask the platform like an experienced cloud operator</h1>
            <p className="platform-page__description">
              The assistant uses the account selected in the left sidebar, routes each request to the right AWS specialist, and streams reasoning with production-safe workflow controls.
            </p>
            <div className="platform-hero-actions">
              <span className="platform-chip">Selected account: {selectedAccount?.name || 'Default MSP'}</span>
              <span className="platform-chip">Smart workflows {smartWorkflowsEnabled ? 'enabled' : 'available'}</span>
              <span className="platform-chip">Streaming responses and routed specialists</span>
            </div>
          </div>
          <div className="platform-chat-shell">
            <div className="platform-chat-layout">
              <div>
                <div className="platform-panel platform-panel--compact" style={{ marginBottom: '16px' }}>
                  <div className={`platform-toolbar__copy platform-chat-context platform-chat-context--${accountTone}`}>
                    <h3 className="platform-toolbar__title">Chat context</h3>
                    <p className="platform-toolbar__subtitle">
                      You are chatting with account: <strong>{selectedAccount?.name || 'Customer-POC'}</strong>
                      {selectedAccount?.account_id ? ` (${selectedAccount.account_id})` : ''}
                    </p>
                    <div className="platform-chat-context__meta">
                      <span className="platform-chat-context__badge">{accountContextLabel}</span>
                      {selectedAccount?.status ? <span className="platform-chat-context__status">Status: {selectedAccount.status}</span> : null}
                    </div>
                  </div>
                </div>

                <div className="platform-chat-transcript">
                  {messages.length === 0 && !isLoading ? (
                    <div className="platform-chat-empty">
                      <div>
                        <h2 className="platform-chat-empty__title">Start with cloud health, cost, or security</h2>
                        <p className="platform-chat-empty__body">
                          Ask a natural-language question and the supervisor will route it to the right specialist agent. Your current account selection controls the AWS account context for the answer.
                        </p>
                        <div className="platform-suggestion-grid">
                          {suggestedPrompts.map((prompt) => (
                            <button
                              key={prompt}
                              type="button"
                              className="platform-suggestion-card"
                              onClick={() => handlePromptPick(prompt)}
                            >
                              {prompt}
                            </button>
                          ))}
                        </div>
                      </div>
                    </div>
                  ) : (
                    <SpaceBetween size="m">
                      {messages.map((msg) => (
                        <MessageDisplay key={msg.id} message={msg} />
                      ))}
                    </SpaceBetween>
                  )}

                  <StreamingIndicator />
                  <div ref={messagesEndRef} />
                </div>

                <div className="platform-chat-composer" style={{ marginTop: '18px' }}>
                  <PromptInput
                    value={inputValue}
                    onChange={({ detail }) => setInputValue(detail.value)}
                    onAction={handleSendMessage}
                    actionButtonAriaLabel="Send message"
                    actionButtonIconName="send"
                    ariaLabel="AI assistant prompt"
                    placeholder="Ask about alarms, spend trends, incidents, performance, compliance, or billing..."
                    minRows={2}
                    maxRows={8}
                    disabled={isLoading}
                  />
                </div>
              </div>

              <div className="platform-chat-aside">
                <div className="platform-panel platform-panel--compact">
                  <div className="platform-toolbar__copy">
                    <h3 className="platform-toolbar__title">How this chat works</h3>
                    <p className="platform-toolbar__subtitle">
                      The supervisor inspects your query, routes to the best AWS specialist, and returns context from the selected account.
                    </p>
                  </div>
                  <ul className="platform-checklist" style={{ marginTop: '14px' }}>
                    <li>Use account switching in the left rail before asking cross-account questions.</li>
                    <li>Ask directly for alarms, incidents, spend changes, or findings for the fastest routing.</li>
                    <li>Workflow approvals appear automatically when automation is enabled.</li>
                  </ul>
                </div>

                <div className="platform-panel platform-panel--compact">
                  <div className="platform-toolbar__copy">
                    <h3 className="platform-toolbar__title">Sample questions</h3>
                    <p className="platform-toolbar__subtitle">Open a category and place a ready-made operator prompt directly into the composer.</p>
                  </div>
                  <div style={{ marginTop: '14px' }}>
                    <SampleQuestions onQuestionClick={handlePromptPick} />
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      }
      navigation={<NavigationPanel />}
      navigationOpen
      navigationWidth={320}
      tools={<WorkflowPanel />}
      toolsWidth={350}
      toolsOpen={workflowPanelOpen && !!activeWorkflowId}
      onToolsChange={({ detail }) => {
        if (!detail.open) closeWorkflowPanel();
      }}
      toolsHide={!activeWorkflowId}
    />
  );
}

export default ChatPage;
