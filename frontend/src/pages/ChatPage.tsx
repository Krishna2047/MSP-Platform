import React, { useRef, useEffect } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Header from '@cloudscape-design/components/header';
import Container from '@cloudscape-design/components/container';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import { useChatStore } from '../store/chatStore';
import { useWorkflowStore } from '../store/workflowStore';
import { useAccountStore } from '../store/accountStore';
import { apiClient } from '../services/api/apiClient';
import { MessageDisplay, StreamingIndicator } from '../components/MessageDisplay';
import { NavigationPanel } from '../components/NavigationPanel';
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
    clearMessages,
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
    const requestStartTime = Date.now();

    try {
      const capturedAgents = new Set<string>();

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
            break;
          }

          case 'content': {
            const content = event.data.chunk || '';
            appendStreamingContent(content);
            break;
          }

          case 'complete': {
            const thinkingData = getAndClearThinkingData();
            const finalMessage: ChatMessage = {
              id: Date.now().toString(),
              content: event.data.full_response || '',
              sender: 'agent',
              timestamp: new Date(),
              thinkingSteps: thinkingData.steps,
              routingDecision: thinkingData.routing || undefined,
            };

            addMessage(finalMessage);

            if (smartWorkflowsEnabled && event.data.workflow_id) {
              setPendingWorkflowId(event.data.workflow_id);
              openWorkflowPanel(event.data.workflow_id, fullAutomationEnabled);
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
          conversation_id: conversationId,
          account: selectedAccount?.value || 'default',
        },
        handleSSEEvent
      );
    } catch (error: any) {
      console.error('Chat error:', error);
      setLoading(false);
      clearStreaming();

      const errorMessage: ChatMessage = {
        id: Date.now().toString(),
        content: `Error: ${error.message || 'Failed to process message'}`,
        sender: 'agent',
        timestamp: new Date(),
      };
      addMessage(errorMessage);
    }
  };

  return (
    <AppLayout
      content={
        <div style={{ paddingBottom: '40px' }}>
          <Header>AI Assistant</Header>

          <Container>
            <div style={{ minHeight: '60vh', overflowY: 'auto', paddingBottom: '20px', backgroundColor: '#f3f4f6', borderRadius: '4px', padding: '20px' }}>
              {messages.map((msg) => (
                <MessageDisplay key={msg.id} message={msg} />
              ))}

              {isLoading && <div style={{ color: '#666', fontStyle: 'italic' }}>Processing your message...</div>}

              <div ref={messagesEndRef} />
            </div>
          </Container>

          <Container>
            <div style={{ display: 'flex', flexDirection: 'column', gap: '12px' }}>
              <textarea
                value={inputValue}
                onChange={(e) => setInputValue(e.target.value)}
                placeholder="Ask about costs, security, performance, or infrastructure..."
                style={{
                  width: '100%',
                  minHeight: '80px',
                  padding: '12px',
                  borderRadius: '4px',
                  border: '1px solid #ddd',
                  fontFamily: 'inherit',
                }}
                disabled={isLoading}
              />
              <Button variant="primary" onClick={handleSendMessage} disabled={isLoading}>
                Send Message
              </Button>
            </div>
          </Container>
        </div>
      }
      navigation={<NavigationPanel />}
      navigationOpen={true}
      toolsHide={true}
    />
  );
}

export default ChatPage;
