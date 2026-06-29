import React, { useEffect, useState } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Tabs from '@cloudscape-design/components/tabs';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Button from '@cloudscape-design/components/button';
import Modal from '@cloudscape-design/components/modal';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import Box from '@cloudscape-design/components/box';
import Badge from '@cloudscape-design/components/badge';
import Table from '@cloudscape-design/components/table';
import Alert from '@cloudscape-design/components/alert';
import { NavigationPanel } from '../components/NavigationPanel';
import { apiClient } from '../services/api/apiClient';
import type { AdminBootstrapResponse, AdminUser, AuditLogEntry, PlatformSettings, PlatformWebhookSettings } from '../types/platform';
import type { Account } from '../types';

function toFriendlyResult(channel: string, status: string, response?: string) {
  if (status === 'sent') {
    return `${channel} delivery test succeeded.`;
  }
  return response || `${channel} delivery test failed. Check the integration settings and try again.`;
}

function maskWebhookUrl(url: string) {
  const trimmed = url.trim();
  if (!trimmed) return 'Not configured';
  if (trimmed.length <= 32) return trimmed;
  return `${trimmed.slice(0, 28)}...${trimmed.slice(-10)}`;
}

function AdminPage() {
  const [users, setUsers] = useState<AdminUser[]>([]);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [webhooks, setWebhooks] = useState<PlatformWebhookSettings | null>(null);
  const [settings, setSettings] = useState<PlatformSettings | null>(null);
  const [auditLogs, setAuditLogs] = useState<AuditLogEntry[]>([]);
  const [showUserModal, setShowUserModal] = useState(false);
  const [userName, setUserName] = useState('');
  const [userEmail, setUserEmail] = useState('');
  const [userRole, setUserRole] = useState('Analyst');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [testResult, setTestResult] = useState('');
  const [webhookDraft, setWebhookDraft] = useState<PlatformWebhookSettings | null>(null);
  const [webhookFeedback, setWebhookFeedback] = useState<{ type: 'success' | 'info' | 'error'; text: string } | null>(null);
  const [removeWebhookTarget, setRemoveWebhookTarget] = useState<'teams' | 'slack' | null>(null);
  const [teamsTestedUrl, setTeamsTestedUrl] = useState('');
  const [teamsConfirmationPending, setTeamsConfirmationPending] = useState(false);
  const [teamsConfirmedUrl, setTeamsConfirmedUrl] = useState('');
  const [isTestingWebhook, setIsTestingWebhook] = useState<'teams' | 'slack' | 'email' | null>(null);

  const load = async () => {
    setLoading(true);
    setError('');
    try {
      const bootstrap: AdminBootstrapResponse = await apiClient.getAdminBootstrap();
      setUsers(bootstrap.users || []);
      setAccounts(bootstrap.accounts || []);
      setWebhooks(bootstrap.webhooks || null);
      setWebhookDraft(bootstrap.webhooks || null);
      setSettings(bootstrap.settings || null);
      setAuditLogs(bootstrap.audit_logs || []);
      if (bootstrap.webhooks?.teams.enabled && bootstrap.webhooks.teams.webhook_url.trim()) {
        setTeamsConfirmedUrl(bootstrap.webhooks.teams.webhook_url.trim());
      }
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Some admin data could not be loaded.');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const createUser = async () => {
    await apiClient.createAdminUser({ name: userName, email: userEmail, role: userRole });
    setShowUserModal(false);
    setUserName('');
    setUserEmail('');
    setUserRole('Analyst');
    await load();
  };

  const removeUser = async (userId: string) => {
    await apiClient.deleteAdminUser(userId);
    await load();
  };

  const saveWebhooks = async () => {
    if (!webhookDraft) return;
    const draftTeamsUrl = webhookDraft.teams.webhook_url.trim();
    const savedTeamsUrl = webhooks?.teams.webhook_url?.trim() || '';
    const needsTeamsValidation = Boolean(
      draftTeamsUrl &&
      draftTeamsUrl !== savedTeamsUrl &&
      teamsConfirmedUrl !== draftTeamsUrl,
    );
    if (needsTeamsValidation) {
      setWebhookFeedback({
        type: 'error',
        text: 'Test the Teams webhook you entered and confirm that the message arrived before saving webhook settings.',
      });
      return;
    }
    const payload: PlatformWebhookSettings = {
      ...webhookDraft,
      teams: {
        ...webhookDraft.teams,
        enabled: Boolean(webhookDraft.teams.webhook_url.trim()),
      },
      slack: {
        ...webhookDraft.slack,
        enabled: Boolean(webhookDraft.slack.webhook_url.trim()),
      },
    };
    const next = await apiClient.configureWebhooks(payload);
    setWebhooks(next);
    setWebhookDraft(next);
    if (next.teams.enabled && next.teams.webhook_url.trim()) {
      setTeamsConfirmedUrl(next.teams.webhook_url.trim());
    } else {
      setTeamsConfirmedUrl('');
    }
    setWebhookFeedback({
      type: 'success',
      text: `Webhook settings saved. Teams alerts are ${next.teams.enabled ? 'active' : 'not configured'}, and Slack alerts are ${next.slack.enabled ? 'active' : 'not configured'}.`,
    });
  };

  const testWebhook = async (channel: 'teams' | 'slack' | 'email') => {
    setIsTestingWebhook(channel);
    try {
      const payload = {
        channel,
        title: `MSP Assistant ${channel} test`,
        message: 'This is a live test message from the Admin settings page.',
        webhook_url:
          channel === 'teams'
            ? webhookDraft?.teams.webhook_url.trim() || undefined
            : channel === 'slack'
              ? webhookDraft?.slack.webhook_url.trim() || undefined
              : undefined,
        channel_name: channel === 'slack' ? webhookDraft?.slack.channel : undefined,
      };
      const result = await apiClient.testNotification(payload);
      setTestResult(toFriendlyResult(channel, result.status, result.response));
      if (channel === 'teams') {
        if (result.status === 'sent' && webhookDraft?.teams.webhook_url.trim()) {
          setTeamsTestedUrl(webhookDraft.teams.webhook_url.trim());
          setTeamsConfirmationPending(true);
          setWebhookFeedback({
            type: 'info',
            text: 'We sent a Teams test message to the URL you entered. Confirm below whether the message arrived before saving.',
          });
        } else {
          setTeamsConfirmationPending(false);
        }
      }
    } finally {
      setIsTestingWebhook(null);
    }
  };

  const requestWebhookRemoval = (channel: 'teams' | 'slack') => {
    setRemoveWebhookTarget(channel);
  };

  const confirmWebhookRemoval = () => {
    if (!webhookDraft || !removeWebhookTarget) return;
    const next: PlatformWebhookSettings = {
      ...webhookDraft,
      [removeWebhookTarget]: removeWebhookTarget === 'teams'
        ? { ...webhookDraft.teams, enabled: false, webhook_url: '' }
        : { ...webhookDraft.slack, enabled: false, webhook_url: '', channel: '#alerts' },
    };
    setWebhookDraft(next);
    if (removeWebhookTarget === 'teams') {
      setTeamsConfirmedUrl('');
      setTeamsTestedUrl('');
      setTeamsConfirmationPending(false);
    }
    setWebhookFeedback({
      type: 'info',
      text: `${removeWebhookTarget === 'teams' ? 'Teams' : 'Slack'} webhook cleared locally. Save webhook settings to apply the removal.`,
    });
    setRemoveWebhookTarget(null);
  };

  const describeWebhookState = (enabled: boolean, url: string) => {
    if (enabled && url.trim()) return { color: 'green' as const, label: 'Active webhook link' };
    if (url.trim()) return { color: 'blue' as const, label: 'Configured webhook link' };
    return { color: 'grey' as const, label: 'Not configured' };
  };

  const confirmTeamsDelivery = (received: boolean) => {
    setTeamsConfirmationPending(false);
    if (received) {
      setTeamsConfirmedUrl(teamsTestedUrl);
      setWebhookFeedback({
        type: 'success',
        text: 'Teams delivery confirmed. You can now save webhook settings to activate this URL for platform alerts.',
      });
    } else {
      setWebhookFeedback({
        type: 'error',
        text: 'Teams message was not confirmed. Re-check the webhook URL and test again before saving.',
      });
      setTeamsConfirmedUrl('');
    }
  };

  const savedTeamsUrl = webhooks?.teams.webhook_url?.trim() || '';
  const draftTeamsUrl = webhookDraft?.teams.webhook_url?.trim() || '';
  const teamsNeedsValidation = Boolean(
    draftTeamsUrl &&
    draftTeamsUrl !== savedTeamsUrl &&
    teamsConfirmedUrl !== draftTeamsUrl,
  );
  const activeTeamsConfigured = Boolean(webhooks?.teams.enabled && savedTeamsUrl);

  const saveSettings = async () => {
    if (!settings) return;
    const next = await apiClient.updatePlatformSettings(settings);
    setSettings(next);
  };

  return (
    <AppLayout
      content={
        <div className="platform-page">
          <div className="platform-page__hero">
            <p className="platform-page__eyebrow">Platform Control</p>
            <h1 className="platform-page__title">Administration, identities, and integration routing</h1>
            <p className="platform-page__description">
              Manage platform users, connected AWS accounts, webhook delivery paths, and operational settings from one enterprise control surface with clearer state visibility and safer change flows.
            </p>
            <div className="platform-hero-actions">
              <span className="platform-chip">Users: {users.length}</span>
              <span className="platform-chip">Accounts: {accounts.length + 1}</span>
              <span className="platform-chip">Teams webhook: {webhookDraft?.teams.webhook_url?.trim() ? 'Configured' : 'Not configured'}</span>
            </div>
          </div>

          {error ? <Alert type="error">{error}</Alert> : null}
          {testResult ? <Alert type="info">{testResult}</Alert> : null}
          {webhookFeedback ? <Alert type={webhookFeedback.type}>{webhookFeedback.text}</Alert> : null}

          <div className="platform-panel">
            <Tabs
              tabs={[
                {
                  label: 'Users',
                  id: 'users',
                  content: (
                    <SpaceBetween size="m">
                      <div className="platform-action-bar">
                        <div className="platform-section-copy">
                          <h2>Workspace users</h2>
                          <p>Invite operators, grant roles, and keep platform access understandable for admins and auditors.</p>
                        </div>
                        <Button variant="primary" onClick={() => setShowUserModal(true)}>
                          Add user
                        </Button>
                      </div>
                      <Table
                        loading={loading}
                        items={users}
                        columnDefinitions={[
                          { id: 'name', header: 'Name', cell: (item: AdminUser) => item.name },
                          { id: 'email', header: 'Email', cell: (item: AdminUser) => item.email },
                          { id: 'role', header: 'Role', cell: (item: AdminUser) => <Badge>{item.role}</Badge> },
                          { id: 'status', header: 'Status', cell: (item: AdminUser) => <Badge color={item.status === 'Active' ? 'green' : 'grey'}>{item.status}</Badge> },
                          {
                            id: 'actions',
                            header: 'Actions',
                            cell: (item: AdminUser) => (
                              <Button onClick={() => removeUser(item.id)} disabled={item.id === 'admin-seed'}>
                                Remove
                              </Button>
                            ),
                          },
                        ]}
                      />
                    </SpaceBetween>
                  ),
                },
                {
                  label: 'AWS Accounts',
                  id: 'accounts',
                  content: (
                    <SpaceBetween size="m">
                      <div className="platform-section-copy">
                        <h2>Connected AWS accounts</h2>
                        <p>Review the current payer workspace and all onboarded customer accounts from the same administration surface.</p>
                      </div>
                      <Alert type="info">Connected AWS accounts are managed from the shared account onboarding flow in the left navigation panel.</Alert>
                      <Button onClick={load}>Refresh accounts</Button>
                      <Table
                        loading={loading}
                        items={accounts}
                        columnDefinitions={[
                          { id: 'name', header: 'Account', cell: (item: Account) => item.name },
                          { id: 'type', header: 'Type', cell: (item: Account) => <Badge>{item.type}</Badge> },
                          { id: 'account_id', header: 'AWS account ID', cell: (item: Account) => item.account_id || 'Current MSP' },
                          { id: 'status', header: 'Status', cell: (item: Account) => <Badge color={item.status === 'active' ? 'green' : item.status === 'pending' ? 'blue' : 'grey'}>{item.status}</Badge> },
                          { id: 'role_name', header: 'Role', cell: (item: Account) => item.role_name || '-' },
                        ]}
                        empty={<Box>No customer accounts are configured yet.</Box>}
                      />
                    </SpaceBetween>
                  ),
                },
                {
                  label: 'Webhooks',
                  id: 'webhooks',
                  content: webhookDraft ? (
                    <SpaceBetween size="m">
                      <div className="platform-toolbar">
                        <div className="platform-toolbar__copy">
                          <h2 className="platform-toolbar__title">Notification delivery routing</h2>
                          <p className="platform-toolbar__subtitle">
                            Configure Teams as the primary alert destination and keep Slack as an optional secondary route for tests or parallel delivery.
                          </p>
                        </div>
                      </div>
                      <Alert type="info">
                        The Teams webhook is the primary delivery target for the platform alerting system. Cost, security, infrastructure, network, audit, and AI monitoring incidents can all use this configured Teams webhook when alert routing is enabled.
                      </Alert>

                      <ColumnLayout columns={2} variant="text-grid">
                        <Container
                          header={
                            <Header
                              variant="h3"
                              actions={<Badge color={describeWebhookState(webhookDraft.teams.enabled, webhookDraft.teams.webhook_url).color}>{describeWebhookState(webhookDraft.teams.enabled, webhookDraft.teams.webhook_url).label}</Badge>}
                            >
                              Microsoft Teams alerts
                            </Header>
                          }
                        >
                          <SpaceBetween size="m">
                            <Box color="text-body-secondary">
                              Used for the live alerting system across incidents, monitoring rules, and notification tests.
                            </Box>
                            <FormField label="Teams webhook URL" description="Paste the incoming webhook URL for the Teams channel that should receive platform alerts.">
                              <Input
                                value={webhookDraft.teams.webhook_url}
                                placeholder="https://...office.com/webhook/..."
                                onChange={({ detail }) => {
                                  setWebhookDraft({ ...webhookDraft, teams: { ...webhookDraft.teams, webhook_url: detail.value } });
                                  if (detail.value.trim() !== teamsConfirmedUrl) {
                                    setTeamsConfirmationPending(false);
                                  }
                                }}
                              />
                            </FormField>
                            {draftTeamsUrl ? (
                              <Alert type={teamsNeedsValidation ? 'warning' : 'success'}>
                                {teamsNeedsValidation
                                  ? 'Test this Teams URL and confirm that the message arrived before saving.'
                                  : 'This Teams URL has been verified for saving.'}
                              </Alert>
                            ) : null}
                            <SpaceBetween direction="horizontal" size="xs">
                              <Button onClick={() => testWebhook('teams')} loading={isTestingWebhook === 'teams'} disabled={!webhookDraft.teams.webhook_url.trim()}>
                                Test Teams
                              </Button>
                            </SpaceBetween>
                          </SpaceBetween>
                        </Container>

                        <Container
                          header={
                            <Header
                              variant="h3"
                              actions={<Badge color={describeWebhookState(webhookDraft.slack.enabled, webhookDraft.slack.webhook_url).color}>{describeWebhookState(webhookDraft.slack.enabled, webhookDraft.slack.webhook_url).label}</Badge>}
                            >
                              Slack alerts
                            </Header>
                          }
                        >
                          <SpaceBetween size="m">
                            <Box color="text-body-secondary">
                              Optional secondary channel for notification routing and delivery testing.
                            </Box>
                            <FormField label="Slack webhook URL" description="Paste the incoming webhook URL if Slack is also used for alert delivery.">
                              <Input
                                value={webhookDraft.slack.webhook_url}
                                placeholder="https://hooks.slack.com/services/..."
                                onChange={({ detail }) => setWebhookDraft({ ...webhookDraft, slack: { ...webhookDraft.slack, webhook_url: detail.value } })}
                              />
                            </FormField>
                            <FormField label="Slack channel" description="Display label used for Slack routing and test notifications.">
                              <Input
                                value={webhookDraft.slack.channel}
                                onChange={({ detail }) => setWebhookDraft({ ...webhookDraft, slack: { ...webhookDraft.slack, channel: detail.value } })}
                              />
                            </FormField>
                            <SpaceBetween direction="horizontal" size="xs">
                              <Button onClick={() => testWebhook('slack')} loading={isTestingWebhook === 'slack'} disabled={!webhookDraft.slack.webhook_url.trim()}>
                                Test Slack
                              </Button>
                              <Button onClick={() => requestWebhookRemoval('slack')} disabled={!webhookDraft.slack.webhook_url.trim()}>
                                Remove webhook
                              </Button>
                            </SpaceBetween>
                          </SpaceBetween>
                        </Container>
                      </ColumnLayout>

                      <Container header={<Header variant="h3">Configured Teams webhook</Header>}>
                        <SpaceBetween size="m">
                          <Box color="text-body-secondary">
                            This saved Teams webhook is used by the full platform alerting system when alert routing is enabled.
                          </Box>
                          <ColumnLayout columns={3} variant="text-grid">
                            <Container fitHeight>
                              <Box variant="awsui-key-label">Status</Box>
                              <Box>
                                <Badge color={activeTeamsConfigured ? 'green' : 'grey'}>
                                  {activeTeamsConfigured ? 'Active webhook link' : 'Not configured'}
                                </Badge>
                              </Box>
                            </Container>
                            <Container fitHeight>
                              <Box variant="awsui-key-label">Saved URL</Box>
                              <Box>{maskWebhookUrl(savedTeamsUrl)}</Box>
                            </Container>
                            <Container fitHeight>
                              <Box variant="awsui-key-label">Actions</Box>
                              <SpaceBetween direction="horizontal" size="xs">
                                <Button onClick={() => testWebhook('teams')} loading={isTestingWebhook === 'teams'} disabled={!draftTeamsUrl}>
                                  Re-test
                                </Button>
                                <Button onClick={() => requestWebhookRemoval('teams')} disabled={!savedTeamsUrl}>
                                  Remove
                                </Button>
                              </SpaceBetween>
                            </Container>
                          </ColumnLayout>
                        </SpaceBetween>
                      </Container>

                      <Container header={<Header variant="h3">Delivery actions</Header>}>
                        <SpaceBetween size="m">
                          <Box color="text-body-secondary">
                            Test first, confirm that the Teams message arrived, and then save webhook settings to activate it for the platform.
                          </Box>
                          <SpaceBetween direction="horizontal" size="xs">
                            <Button onClick={() => testWebhook('email')} loading={isTestingWebhook === 'email'}>Test Email</Button>
                            <Button variant="primary" onClick={saveWebhooks} disabled={teamsNeedsValidation}>
                              Save webhook settings
                            </Button>
                          </SpaceBetween>
                        </SpaceBetween>
                      </Container>
                    </SpaceBetween>
                  ) : (
                    <Box>Loading webhooks...</Box>
                  ),
                },
                {
                  label: 'Settings',
                  id: 'settings',
                  content: settings ? (
                    <SpaceBetween size="m">
                      <div className="platform-section-copy">
                        <h2>Platform defaults</h2>
                        <p>Define shared reporting, timezone, and notification defaults used across the broader SaaS workspace.</p>
                      </div>
                      <div className="platform-form-grid platform-form-grid--compact">
                        <FormField label="Alert email">
                          <Input value={settings.alert_email} onChange={({ detail }) => setSettings({ ...settings, alert_email: detail.value })} />
                        </FormField>
                        <FormField label="Report frequency">
                          <Input value={settings.report_frequency} onChange={({ detail }) => setSettings({ ...settings, report_frequency: detail.value })} />
                        </FormField>
                        <FormField label="Timezone">
                          <Input value={settings.timezone} onChange={({ detail }) => setSettings({ ...settings, timezone: detail.value })} />
                        </FormField>
                        <FormField label="Currency">
                          <Input value={settings.currency} onChange={({ detail }) => setSettings({ ...settings, currency: detail.value })} />
                        </FormField>
                      </div>
                      <Button variant="primary" onClick={saveSettings}>
                        Save settings
                      </Button>
                    </SpaceBetween>
                  ) : (
                    <Box>Loading settings...</Box>
                  ),
                },
                {
                  label: 'Audit Logs',
                  id: 'audit',
                  content: (
                    <SpaceBetween size="m">
                      <div className="platform-section-copy">
                        <h2>Audit trail</h2>
                        <p>Track configuration changes, user actions, and operational events in a single review-friendly log.</p>
                      </div>
                      <Table
                        loading={loading}
                        items={auditLogs}
                        columnDefinitions={[
                          { id: 'timestamp', header: 'Timestamp', cell: (item: AuditLogEntry) => new Date(item.timestamp).toLocaleString() },
                          { id: 'user', header: 'User', cell: (item: AuditLogEntry) => item.user },
                          { id: 'action', header: 'Action', cell: (item: AuditLogEntry) => item.action },
                          { id: 'details', header: 'Details', cell: (item: AuditLogEntry) => item.details },
                        ]}
                      />
                    </SpaceBetween>
                  ),
                },
              ]}
            />
          </div>

          <Modal
            onDismiss={() => setTeamsConfirmationPending(false)}
            visible={teamsConfirmationPending}
            header="Did the Teams test message arrive?"
            footer={
              <Box float="right">
                <SpaceBetween direction="horizontal" size="xs">
                  <Button onClick={() => confirmTeamsDelivery(false)} variant="link">
                    No, test again
                  </Button>
                  <Button variant="primary" onClick={() => confirmTeamsDelivery(true)}>
                    Yes, I received it
                  </Button>
                </SpaceBetween>
              </Box>
            }
          >
            <SpaceBetween size="m">
              <Alert type="info">
                We sent a test message to the Teams webhook URL you entered. Confirm whether the message appeared in your Teams channel before saving the webhook settings.
              </Alert>
              <Box color="text-body-secondary">
                Tested URL: <strong>{maskWebhookUrl(teamsTestedUrl)}</strong>
              </Box>
            </SpaceBetween>
          </Modal>

          <Modal
            onDismiss={() => setRemoveWebhookTarget(null)}
            visible={Boolean(removeWebhookTarget)}
            header={`Remove ${removeWebhookTarget === 'teams' ? 'Teams' : 'Slack'} webhook?`}
            footer={
              <Box float="right">
                <SpaceBetween direction="horizontal" size="xs">
                  <Button onClick={() => setRemoveWebhookTarget(null)} variant="link">
                    Cancel
                  </Button>
                  <Button variant="primary" onClick={confirmWebhookRemoval}>
                    Remove webhook
                  </Button>
                </SpaceBetween>
              </Box>
            }
          >
            <SpaceBetween size="m">
              <Alert type="warning">
                {removeWebhookTarget === 'teams'
                  ? 'The Teams webhook is used by the platform alerting system. Removing it will stop Teams alert delivery after you save webhook settings.'
                  : 'Removing the Slack webhook will stop Slack alert delivery after you save webhook settings.'}
              </Alert>
              <Box color="text-body-secondary">
                This action only updates the form first. Click <strong>Save webhook settings</strong> to apply the removal permanently.
              </Box>
            </SpaceBetween>
          </Modal>

          <Modal
            onDismiss={() => setShowUserModal(false)}
            visible={showUserModal}
            header="Add user"
            footer={
              <Box float="right">
                <SpaceBetween direction="horizontal" size="xs">
                  <Button onClick={() => setShowUserModal(false)} variant="link">
                    Cancel
                  </Button>
                  <Button variant="primary" onClick={createUser}>
                    Send invite
                  </Button>
                </SpaceBetween>
              </Box>
            }
          >
            <SpaceBetween size="m">
              <FormField label="Name">
                <Input value={userName} onChange={(e) => setUserName(e.detail.value)} />
              </FormField>
              <FormField label="Email address">
                <Input value={userEmail} onChange={(e) => setUserEmail(e.detail.value)} />
              </FormField>
              <FormField label="Role">
                <select value={userRole} onChange={(event) => setUserRole(event.target.value)} style={{ width: '100%', padding: 8, borderRadius: 8 }}>
                  <option>Admin</option>
                  <option>Analyst</option>
                  <option>Viewer</option>
                </select>
              </FormField>
            </SpaceBetween>
          </Modal>
        </div>
      }
      navigation={<NavigationPanel />}
      navigationOpen={true}
      toolsHide={true}
    />
  );
}

export default AdminPage;
