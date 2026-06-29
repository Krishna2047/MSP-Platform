// frontend/src/components/NavigationPanel.tsx
/**
 * Left-sidebar navigation panel for the MSP assistant.
 */

import React from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import { useAuth } from '../hooks/useAuth';
import { useChatStore } from '../store/chatStore';
import { AccountContextBar } from './AccountContextBar';
import { WorkflowSelector } from './WorkflowSelector';
import { HealthDashboard } from './HealthDashboard';
import { ApprovalCards } from './ApprovalCards';

export function NavigationPanel() {
  const navigate = useNavigate();
  const location = useLocation();
  const { signOut, user } = useAuth();
  const { clearMessages } = useChatStore();

  const navigationItems = [
    { text: 'Costs', href: '/costs', hint: 'Spend analytics' },
    { text: 'Chat', href: '/chat', hint: 'AI operations copilot' },
    { text: 'Reports', href: '/reports', hint: 'Exports and schedules' },
    { text: 'Alerts', href: '/alerts', hint: 'Incidents and routing' },
    { text: 'Security', href: '/security', hint: 'Inventory and posture' },
    { text: 'Infracost', href: '/infracost', hint: 'IaC cost analysis' },
    { text: 'Admin', href: '/admin', hint: 'Accounts and integrations' },
  ];

  return (
    <div className="platform-nav">
      <AccountContextBar variant="sidebar" />

      <div className="platform-nav-card">
        <p className="platform-nav__section-label">Workspace</p>
        <div style={{ marginBottom: '14px' }}>
          <Box fontSize="heading-m" fontWeight="bold">AWS MSP Smart Agent</Box>
          <Box color="text-body-secondary" fontSize="body-s">
            Unified cost, security, automation, and AI operations workspace.
          </Box>
        </div>
        <div className="platform-nav__items">
          {navigationItems.map((item) => {
            const active = location.pathname === item.href;
            return (
              <button
                key={item.href}
                type="button"
                className={`platform-nav__item${active ? ' platform-nav__item--active' : ''}`}
                onClick={() => navigate(item.href)}
              >
                <span>
                  <span style={{ display: 'block', fontWeight: 700 }}>{item.text}</span>
                  <span style={{ display: 'block', marginTop: '3px', fontSize: '12px', opacity: 0.78 }}>{item.hint}</span>
                </span>
                <span className="platform-nav__item-badge" />
              </button>
            );
          })}
        </div>
      </div>

      <div className="platform-section-stack">
        <WorkflowSelector />
        <ApprovalCards onApprovalProcessed={() => undefined} />
      </div>

      <HealthDashboard />

      <div className="platform-nav-user">
        <p className="platform-nav__section-label">Signed In</p>
        <SpaceBetween size="m">
          <div>
            <Box fontWeight="bold">{user?.email || 'Unknown user'}</Box>
            <Box color="text-body-secondary" fontSize="body-s">
              Workspace access and alerts follow your current account context.
            </Box>
          </div>
          <Button fullWidth variant="normal" onClick={signOut}>
            Sign out
          </Button>
          <Button fullWidth iconName="delete-marker" variant="normal" onClick={clearMessages}>
            Clear chat
          </Button>
        </SpaceBetween>
      </div>

    </div>
  );
}
