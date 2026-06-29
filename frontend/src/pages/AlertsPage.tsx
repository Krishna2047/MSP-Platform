import React, { useEffect, useMemo, useState } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Badge from '@cloudscape-design/components/badge';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Table from '@cloudscape-design/components/table';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Tabs from '@cloudscape-design/components/tabs';
import Button from '@cloudscape-design/components/button';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import Multiselect from '@cloudscape-design/components/multiselect';
import { NavigationPanel } from '../components/NavigationPanel';
import { apiClient } from '../services/api/apiClient';
import { useAccountStore } from '../store/accountStore';
import type {
  MonitoringConfig,
  MonitoringCoverageAccount,
  MonitoringIncident,
  MonitoringRun,
  MonitoringSummary,
  MonitoringWorkerStatus,
  NotificationHistoryEntry,
  PlatformWebhookSettings,
} from '../types/platform';

const categoryLabels: Record<string, string> = {
  cost: 'Cost & billing',
  security: 'Security findings',
  infrastructure: 'Infrastructure health',
  network: 'Network & traffic',
  audit: 'CloudTrail & audit',
  ai_ml: 'AI / Bedrock usage',
  observability: 'CloudWatch observability',
};

const severityOptions = ['critical', 'high', 'medium', 'low'];

const COST_EXPLORER_REQUEST_PRICE_USD = 0.01;
const COST_EXPLORER_REQUESTS_PER_COST_RUN = 3;

const fallbackConfig: MonitoringConfig = {
  enabled: true,
  selected_accounts: ['__all__'],
  suppression_minutes: 120,
  auto_resolve_after_minutes: 180,
  teams: {
    enabled: true,
    minimum_severity: 'medium',
  },
  categories: {},
};

function severityBadge(severity: string) {
  const normalized = severity.toLowerCase();
  return (
    <Badge color={normalized === 'critical' || normalized === 'high' ? 'red' : normalized === 'medium' ? 'blue' : 'grey'}>
      {normalized}
    </Badge>
  );
}

function workerStatusBadge(status: MonitoringWorkerStatus['status']) {
  if (status === 'healthy') {
    return <Badge color="green">Healthy</Badge>;
  }
  if (status === 'stale') {
    return <Badge color="blue">Stale</Badge>;
  }
  if (status === 'offline') {
    return <Badge color="red">Offline</Badge>;
  }
  return <Badge color="grey">Unknown</Badge>;
}

function coverageBadge(status: MonitoringCoverageAccount['status']) {
  if (status === 'full') {
    return <Badge color="green">Full coverage</Badge>;
  }
  if (status === 'partial') {
    return <Badge color="blue">Partial coverage</Badge>;
  }
  if (status === 'baseline') {
    return <Badge color="blue">CloudWatch-first</Badge>;
  }
  if (status === 'limited') {
    return <Badge color="red">Limited</Badge>;
  }
  return <Badge color="grey">Unknown</Badge>;
}

function runStatusBadge(status?: MonitoringRun['status']) {
  if (status === 'completed') {
    return <Badge color="green">completed</Badge>;
  }
  if (status === 'failed') {
    return <Badge color="red">failed</Badge>;
  }
  if (status === 'running') {
    return <Badge color="blue">running</Badge>;
  }
  if (status === 'queued') {
    return <Badge color="blue">queued</Badge>;
  }
  return <Badge color="grey">legacy</Badge>;
}

function formatWorkerAge(ageSeconds?: number | null) {
  if (ageSeconds == null) {
    return 'No heartbeat yet';
  }
  if (ageSeconds < 60) {
    return `${Math.round(ageSeconds)} sec ago`;
  }
  const minutes = Math.round(ageSeconds / 60);
  if (minutes < 60) {
    return `${minutes} min ago`;
  }
  const hours = Math.round(minutes / 60);
  return `${hours} hr ago`;
}

function AlertsPage() {
  const accounts = useAccountStore((state) => state.accounts);
  const selectedAccount = useAccountStore((state) => state.selectedAccount);
  const [monitoringConfig, setMonitoringConfig] = useState<MonitoringConfig>(fallbackConfig);
  const [summary, setSummary] = useState<MonitoringSummary | null>(null);
  const [activeIncidents, setActiveIncidents] = useState<MonitoringIncident[]>([]);
  const [resolvedIncidents, setResolvedIncidents] = useState<MonitoringIncident[]>([]);
  const [runs, setRuns] = useState<MonitoringRun[]>([]);
  const [history, setHistory] = useState<NotificationHistoryEntry[]>([]);
  const [webhooks, setWebhooks] = useState<PlatformWebhookSettings | null>(null);
  const [workerStatus, setWorkerStatus] = useState<MonitoringWorkerStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<{ type: 'success' | 'error' | 'info'; text: string } | null>(null);

  const accountOptions = useMemo(
    () => [
      { label: 'All configured accounts (Recommended)', value: '__all__' },
      { label: 'Customer-POC', value: 'default' },
      ...accounts.map((account) => ({
        label: account.account_id ? `${account.name} (${account.account_id})` : account.name,
        value: account.id,
      })),
    ],
    [accounts],
  );

  const monitoredAccountCount = useMemo(() => {
    const selected = monitoringConfig.selected_accounts || ['__all__'];
    const configuredCount = accounts.length + 1;
    if (selected.includes('__all__')) {
      return configuredCount;
    }
    return Math.max(selected.length, 1);
  }, [accounts.length, monitoringConfig.selected_accounts]);

  const monitoringEstimate = useMemo(() => {
    const categories = monitoringConfig.categories || {};
    const monthlyRunsByCategory = Object.entries(categories).reduce<Record<string, number>>((acc, [key, value]) => {
      if (!value?.enabled) {
        acc[key] = 0;
        return acc;
      }
      const frequency = Math.max(Number(value.frequency_minutes || 0), 1);
      acc[key] = Math.round((60 / frequency) * 24 * 30);
      return acc;
    }, {});

    const costRuns = monthlyRunsByCategory.cost || 0;
    const estimatedCeRequests = monitoredAccountCount * costRuns * COST_EXPLORER_REQUESTS_PER_COST_RUN;
    const estimatedCeCost = estimatedCeRequests * COST_EXPLORER_REQUEST_PRICE_USD;

    return {
      monthlyRunsByCategory,
      estimatedCeRequests,
      estimatedCeCost,
      workerSchedule: 'Every 5 minutes by EC2 cron (default)',
    };
  }, [monitoredAccountCount, monitoringConfig.categories]);

  const teamsWebhookConfigured = Boolean(webhooks?.teams.webhook_url?.trim());
  const teamsRoutingActive = Boolean(teamsWebhookConfigured && monitoringConfig.teams.enabled && monitoringConfig.enabled);
  const lastTeamsDelivery = useMemo(
    () => history.find((item) => item.channel === 'teams'),
    [history],
  );
  const coverageAccounts = summary?.coverage_accounts || [];

  const loadData = async () => {
    setLoading(true);
    try {
      const [config, monitorSummary, active, resolved, runHistory, notificationHistory, webhookSettings, monitoringWorker] = await Promise.all([
        apiClient.getMonitoringConfig(),
        apiClient.getMonitoringSummary(),
        apiClient.getMonitoringIncidents({ status: 'active', limit: 200 }),
        apiClient.getMonitoringIncidents({ status: 'resolved', limit: 200 }),
        apiClient.getMonitoringRuns(50),
        apiClient.getNotificationHistory(),
        apiClient.getWebhookSettings(),
        apiClient.getMonitoringWorkerStatus(),
      ]);
      setMonitoringConfig(config);
      setSummary(monitorSummary);
      setActiveIncidents(active);
      setResolvedIncidents(resolved);
      setRuns(runHistory);
      setHistory(notificationHistory);
      setWebhooks(webhookSettings);
      setWorkerStatus(monitoringWorker);
      setFeedback(null);
    } catch (error) {
      setFeedback({ type: 'error', text: error instanceof Error ? error.message : 'Failed to load monitoring data.' });
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadData().catch(() => undefined);
  }, []);

  const updateCategory = (categoryKey: string, patch: Partial<MonitoringConfig['categories'][string]>) => {
    setMonitoringConfig((current) => ({
      ...current,
      categories: {
        ...current.categories,
        [categoryKey]: {
          ...current.categories[categoryKey],
          ...patch,
        },
      },
    }));
  };

  const updateThreshold = (categoryKey: string, thresholdKey: string, rawValue: string) => {
    const nextValue = Number(rawValue || 0);
    updateCategory(categoryKey, {
      thresholds: {
        ...monitoringConfig.categories[categoryKey]?.thresholds,
        [thresholdKey]: Number.isFinite(nextValue) ? nextValue : 0,
      },
    });
  };

  const saveMonitoringConfig = async () => {
    setSaving(true);
    try {
      const updated = await apiClient.updateMonitoringConfig(monitoringConfig);
      setMonitoringConfig(updated);
      setFeedback({ type: 'success', text: 'Monitoring configuration saved.' });
    } catch (error) {
      setFeedback({ type: 'error', text: error instanceof Error ? error.message : 'Failed to save monitoring configuration.' });
    } finally {
      setSaving(false);
    }
  };

  const saveTeamsWebhook = async () => {
    if (!webhooks) return;
    setSaving(true);
    try {
      const updated = await apiClient.configureWebhooks({
        teams: webhooks.teams,
      });
      setWebhooks(updated);
      setFeedback({ type: 'success', text: 'Teams webhook settings saved.' });
    } catch (error) {
      setFeedback({ type: 'error', text: error instanceof Error ? error.message : 'Failed to save Teams webhook.' });
    } finally {
      setSaving(false);
    }
  };

  const runMonitoringNow = async () => {
    setSaving(true);
    try {
      const result = await apiClient.runMonitoringEvaluation(
        monitoringConfig.selected_accounts.includes('__all__') ? undefined : monitoringConfig.selected_accounts,
      );
      await loadData();
      setFeedback({
        type: 'info',
        text: `Monitoring run queued. Status: ${result.status || 'queued'}. Manual runs refresh incidents and run history only; Teams alerts are sent by the scheduled EC2 worker when new issues are detected.`,
      });
    } catch (error) {
      setFeedback({ type: 'error', text: error instanceof Error ? error.message : 'Failed to run monitoring.' });
    } finally {
      setSaving(false);
    }
  };

  const testTeamsWebhook = async () => {
    setSaving(true);
    try {
      const result = await apiClient.testNotification({
        channel: 'teams',
        title: 'MSP Assistant monitoring test',
        message: 'This is a live Teams delivery test from the 24/7 monitoring center.',
      });
      setFeedback({
        type: result.status === 'sent' ? 'success' : 'error',
        text: result.response || 'Teams test completed.',
      });
      await loadData();
    } catch (error) {
      setFeedback({ type: 'error', text: error instanceof Error ? error.message : 'Teams test failed.' });
    } finally {
      setSaving(false);
    }
  };

  const renderThresholdInputs = (categoryKey: string) => {
    const thresholds = monitoringConfig.categories[categoryKey]?.thresholds || {};
    const entries = Object.entries(thresholds);
    if (!entries.length) {
      return <Box color="text-body-secondary">No custom thresholds for this category.</Box>;
    }
    return (
      <ColumnLayout columns={2} variant="text-grid">
        {entries.map(([thresholdKey, value]) => (
          <FormField key={thresholdKey} label={thresholdKey.replace(/_/g, ' ')}>
            <Input
              type="number"
              value={String(value)}
              onChange={({ detail }) => updateThreshold(categoryKey, thresholdKey, detail.value)}
            />
          </FormField>
        ))}
      </ColumnLayout>
    );
  };

  const applyLowCostPreset = () => {
    setMonitoringConfig((current) => ({
      ...current,
      categories: {
        ...current.categories,
        cost: {
          ...current.categories.cost,
          frequency_minutes: 1440,
        },
        security: {
          ...current.categories.security,
          frequency_minutes: 30,
        },
        infrastructure: {
          ...current.categories.infrastructure,
          frequency_minutes: 15,
        },
        network: {
          ...current.categories.network,
          frequency_minutes: 30,
        },
        audit: {
          ...current.categories.audit,
          frequency_minutes: 30,
        },
        ai_ml: {
          ...current.categories.ai_ml,
          frequency_minutes: 180,
        },
        observability: {
          ...current.categories.observability,
          frequency_minutes: 15,
        },
      },
    }));
    setFeedback({
      type: 'info',
      text: 'Low-cost monitoring preset applied locally. Save monitoring configuration to make it active.',
    });
  };

  const pauseMonitoring = async () => {
    setSaving(true);
    try {
      const updated = await apiClient.updateMonitoringConfig({ enabled: false });
      setMonitoringConfig(updated);
      setFeedback({
        type: 'success',
        text: 'Monitoring paused. The cron worker can still run, but it will skip all checks while monitoring is disabled.',
      });
      await loadData();
    } catch (error) {
      setFeedback({ type: 'error', text: error instanceof Error ? error.message : 'Failed to pause monitoring.' });
    } finally {
      setSaving(false);
    }
  };

  return (
    <AppLayout
      content={
        <div className="platform-page">
          <div className="platform-page__hero">
            <p className="platform-page__eyebrow">Incident Command</p>
            <h1 className="platform-page__title">24/7 AWS Monitoring & Teams Alerting</h1>
            <p className="platform-page__description">
              Watch real AWS cost, security, infrastructure, network, audit, and Bedrock signals across your configured accounts with a central monitoring control plane and clear delivery routing.
            </p>
            <div className="platform-hero-actions">
              <span className="platform-chip">Monitored accounts: {monitoredAccountCount}</span>
              <span className="platform-chip">Teams routing: {teamsRoutingActive ? 'Active' : 'Needs attention'}</span>
              <span className="platform-chip">Worker: {monitoringEstimate.workerSchedule}</span>
            </div>
          </div>

          <div className="platform-panel platform-panel--compact">
            <div className="platform-action-bar">
              <div className="platform-section-copy">
                <h2>Run, pause, and verify alerting from one place</h2>
                <p>
                  The browser only calls the API when you open this page, refresh, save settings, or trigger a manual evaluation. Continuous monitoring and Teams delivery run from the EC2 cron worker every 5 minutes, not from repeated frontend polling.
                </p>
              </div>
              <div className="platform-action-bar__group">
                <Button onClick={loadData} loading={loading}>
                  Refresh
                </Button>
                <Button onClick={pauseMonitoring} loading={saving} disabled={!monitoringConfig.enabled}>
                  Pause monitoring now
                </Button>
                <Button variant="primary" onClick={runMonitoringNow} loading={saving}>
                  Run monitoring now (silent)
                </Button>
              </div>
            </div>
          </div>

          <Alert type="info">
            This control center watches real AWS signals across your configured accounts using Cost Explorer, CloudWatch, Security Hub, GuardDuty, Inspector, CloudTrail, ELB, EC2, RDS, and Bedrock-aware checks. The left sidebar account still controls page context, but scheduled monitoring can target all configured accounts at once.
          </Alert>

          <Alert type="info">
            Current page context: <strong>{selectedAccount?.name || 'Customer-POC'}</strong>
            {selectedAccount?.account_id ? ` (${selectedAccount.account_id})` : ''}. Monitoring scope is controlled below in the configuration tab.
          </Alert>

          <div className="platform-panel">
            <SpaceBetween size="m">
              <div className="platform-toolbar">
                <div className="platform-toolbar__copy">
                  <h2 className="platform-toolbar__title">Monitoring Worker Status</h2>
                  <p className="platform-toolbar__subtitle">
                    This is the machine that should be running the 24/7 cron job. If the heartbeat is healthy, scheduled monitoring is reporting back to the platform automatically.
                  </p>
                </div>
                <div>{workerStatusBadge(workerStatus?.status || 'unknown')}</div>
              </div>
              <ColumnLayout columns={4} variant="text-grid">
                <div className="platform-shell-card platform-shell-card--muted">
                  <Box variant="awsui-key-label">Last heartbeat</Box>
                  <div style={{ marginTop: 10, fontWeight: 700, color: 'var(--app-text)' }}>
                    {workerStatus?.last_heartbeat_at ? new Date(workerStatus.last_heartbeat_at).toLocaleString() : 'No heartbeat yet'}
                  </div>
                  <div style={{ marginTop: 6, color: 'var(--app-text-muted)' }}>{formatWorkerAge(workerStatus?.age_seconds)}</div>
                </div>
                <div className="platform-shell-card platform-shell-card--muted">
                  <Box variant="awsui-key-label">EC2 identity</Box>
                  <div style={{ marginTop: 10, fontWeight: 700, color: 'var(--app-text)' }}>
                    {workerStatus?.instance_name || workerStatus?.instance_id || workerStatus?.hostname || 'Unknown worker'}
                  </div>
                  <div style={{ marginTop: 6, color: 'var(--app-text-muted)' }}>
                    {workerStatus?.instance_id || 'Instance ID not reported'}
                  </div>
                </div>
                <div className="platform-shell-card platform-shell-card--muted">
                  <Box variant="awsui-key-label">Region and network</Box>
                  <div style={{ marginTop: 10, color: 'var(--app-text)' }}>
                    Region: {workerStatus?.region || workerStatus?.availability_zone?.slice(0, -1) || 'Unknown'}
                  </div>
                  <div style={{ marginTop: 6, color: 'var(--app-text-muted)' }}>
                    Private IP: {workerStatus?.private_ip || 'Not reported'}
                  </div>
                  <div style={{ marginTop: 6, color: 'var(--app-text-muted)' }}>
                    Public IP: {workerStatus?.public_ip || 'Not reported'}
                  </div>
                </div>
                <div className="platform-shell-card platform-shell-card--muted">
                  <Box variant="awsui-key-label">Worker runtime</Box>
                  <div style={{ marginTop: 10, color: 'var(--app-text)' }}>
                    Interval: every {workerStatus?.expected_interval_minutes || 5} min
                  </div>
                  <div style={{ marginTop: 6, color: 'var(--app-text-muted)' }}>
                    Type: {workerStatus?.worker_type || 'Unknown'}
                  </div>
                  <div style={{ marginTop: 6, color: 'var(--app-text-muted)' }}>
                    Host: {workerStatus?.hostname || 'Not reported'}
                  </div>
                </div>
              </ColumnLayout>
              <Alert type={workerStatus?.status === 'healthy' ? 'success' : workerStatus?.status === 'stale' ? 'warning' : workerStatus?.status === 'offline' ? 'error' : 'info'}>
                {workerStatus?.status_reason || 'No worker heartbeat has been recorded yet. Install the cron worker on your Linux EC2 instance to enable true 24/7 monitoring.'}
              </Alert>
            </SpaceBetween>
          </div>

          <div className="platform-panel">
            <SpaceBetween size="m">
              <div className="platform-toolbar">
                <div className="platform-toolbar__copy">
                  <h2 className="platform-toolbar__title">Account Monitoring Coverage</h2>
                  <p className="platform-toolbar__subtitle">
                    This tells you how each configured account is actually being monitored. CloudWatch and CloudTrail form the baseline, while GuardDuty, Security Hub, and Inspector add deeper security coverage when available.
                  </p>
                </div>
              </div>
              <Table
                loading={loading}
                items={coverageAccounts}
                wrapLines
                columnDefinitions={[
                  {
                    id: 'account',
                    header: 'AWS account',
                    cell: (item: MonitoringCoverageAccount) => item.account_id ? `${item.account_name} (${item.account_id})` : item.account_name,
                  },
                  {
                    id: 'status',
                    header: 'Coverage',
                    cell: (item: MonitoringCoverageAccount) => coverageBadge(item.status),
                  },
                  {
                    id: 'features',
                    header: 'Available signals',
                    cell: (item: MonitoringCoverageAccount) => `${item.available_features}/${item.total_features}`,
                  },
                  {
                    id: 'baseline',
                    header: 'Baseline',
                    cell: (item: MonitoringCoverageAccount) =>
                      `CloudWatch ${item.features.cloudwatch?.available ? 'yes' : 'no'} / CloudTrail ${item.features.cloudtrail?.available ? 'yes' : 'no'}`,
                  },
                  {
                    id: 'security',
                    header: 'Security stack',
                    cell: (item: MonitoringCoverageAccount) =>
                      `GuardDuty ${item.features.guardduty?.available ? 'yes' : 'no'}, Security Hub ${item.features.securityhub?.available ? 'yes' : 'no'}, Inspector ${item.features.inspector?.available ? 'yes' : 'no'}`,
                  },
                  {
                    id: 'reason',
                    header: 'Status details',
                    cell: (item: MonitoringCoverageAccount) => item.status_reason,
                  },
                ]}
                empty={<Box>No account coverage data yet. Run monitoring once or wait for the cron worker to report back.</Box>}
              />
            </SpaceBetween>
          </div>

          {feedback ? <Alert type={feedback.type}>{feedback.text}</Alert> : null}

          <div className="platform-grid platform-grid--metrics">
            <div className="platform-stat-card">
              <div className="platform-stat-card__label">Active incidents</div>
              <div className="platform-stat-card__value">{summary?.active_total || 0}</div>
              <div className="platform-stat-card__meta">Open items currently requiring review or automated follow-up.</div>
            </div>
            <div className="platform-stat-card">
              <div className="platform-stat-card__label">Critical active</div>
              <div className="platform-stat-card__value">{summary?.critical_active || 0}</div>
              <div className="platform-stat-card__meta">Highest-severity incidents currently in flight.</div>
            </div>
            <div className="platform-stat-card">
              <div className="platform-stat-card__label">High active</div>
              <div className="platform-stat-card__value">{summary?.high_active || 0}</div>
              <div className="platform-stat-card__meta">High-priority incidents still awaiting closure.</div>
            </div>
            <div className="platform-stat-card">
              <div className="platform-stat-card__label">Last run</div>
              <div className="platform-stat-card__meta" style={{ marginTop: 14, fontWeight: 700, color: 'var(--app-text)' }}>
                {summary?.last_run?.completed_at ? new Date(summary.last_run.completed_at).toLocaleString() : 'Not yet run'}
              </div>
            </div>
          </div>

          <div className="platform-panel">
            <Tabs
              tabs={[
                {
                  id: 'active-incidents',
                  label: `Active incidents (${activeIncidents.length})`,
                  content: (
                    <Table
                      loading={loading}
                      items={activeIncidents}
                      wrapLines
                      columnDefinitions={[
                        {
                          id: 'detected',
                          header: 'Detected',
                          cell: (item: MonitoringIncident) => new Date(item.detected_at).toLocaleString(),
                        },
                        {
                          id: 'severity',
                          header: 'Severity',
                          cell: (item: MonitoringIncident) => severityBadge(item.severity),
                        },
                        {
                          id: 'category',
                          header: 'Category',
                          cell: (item: MonitoringIncident) => categoryLabels[item.category] || item.category,
                        },
                        {
                          id: 'account',
                          header: 'AWS account',
                          cell: (item: MonitoringIncident) => item.account_id ? `${item.account_name} (${item.account_id})` : item.account_name,
                        },
                        {
                          id: 'title',
                          header: 'Issue',
                          cell: (item: MonitoringIncident) => item.title,
                        },
                        {
                          id: 'details',
                          header: 'Details',
                          cell: (item: MonitoringIncident) => item.message || '-',
                        },
                        {
                          id: 'resource',
                          header: 'Resource',
                          cell: (item: MonitoringIncident) => item.resource_id || '-',
                        },
                        {
                          id: 'count',
                          header: 'Count',
                          cell: (item: MonitoringIncident) => item.occurrence_count,
                        },
                        {
                          id: 'message',
                          header: 'Recommended action',
                          cell: (item: MonitoringIncident) => item.recommended_action,
                        },
                      ]}
                      empty={<Box>No active monitoring incidents.</Box>}
                    />
                  ),
                },
                {
                  id: 'monitoring-config',
                  label: 'Monitoring setup',
                  content: (
                    <SpaceBetween size="l">
                      <ColumnLayout columns={2}>
                        <FormField label="Monitoring status">
                          <label style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                            <input
                              type="checkbox"
                              checked={monitoringConfig.enabled}
                              onChange={(event) => setMonitoringConfig((current) => ({ ...current, enabled: event.target.checked }))}
                            />
                            Enable 24/7 monitoring
                          </label>
                        </FormField>
                        <FormField label="Teams minimum severity">
                          <select
                            value={monitoringConfig.teams.minimum_severity}
                            onChange={(event) =>
                              setMonitoringConfig((current) => ({
                                ...current,
                                teams: { ...current.teams, minimum_severity: event.target.value },
                              }))
                            }
                            style={{ width: '100%', padding: 8, borderRadius: 8 }}
                          >
                            {severityOptions.map((option) => (
                              <option key={option} value={option}>
                                {option}
                              </option>
                            ))}
                          </select>
                        </FormField>
                      </ColumnLayout>

                      <ColumnLayout columns={3}>
                        <FormField label="Monitoring scope">
                          <Multiselect
                            selectedOptions={(monitoringConfig.selected_accounts || []).map((value) => {
                              const match = accountOptions.find((option) => option.value === value);
                              return match || { label: value, value };
                            })}
                            options={accountOptions}
                            onChange={({ detail }) =>
                              setMonitoringConfig((current) => ({
                                ...current,
                                selected_accounts: detail.selectedOptions.map((option) => option.value || '').filter(Boolean),
                              }))
                            }
                          />
                        </FormField>
                        <FormField label="Suppression window (minutes)">
                          <Input
                            type="number"
                            value={String(monitoringConfig.suppression_minutes)}
                            onChange={({ detail }) =>
                              setMonitoringConfig((current) => ({ ...current, suppression_minutes: Number(detail.value || 0) }))
                            }
                          />
                        </FormField>
                        <FormField label="Auto resolve after (minutes)">
                          <Input
                            type="number"
                            value={String(monitoringConfig.auto_resolve_after_minutes)}
                            onChange={({ detail }) =>
                              setMonitoringConfig((current) => ({ ...current, auto_resolve_after_minutes: Number(detail.value || 0) }))
                            }
                          />
                        </FormField>
                      </ColumnLayout>

                      <Container className="widget-shell" header={<Header variant="h2">Teams routing</Header>}>
                        <SpaceBetween size="m">
                          <Alert type="info">
                            Teams alerts use the same webhook integration configured in Admin. Save the webhook here once, then the monitoring engine can send real incidents automatically.
                          </Alert>
                          <ColumnLayout columns={3} variant="text-grid">
                            <Container fitHeight>
                              <Box variant="awsui-key-label">Webhook link</Box>
                              <Box>{teamsWebhookConfigured ? 'Configured' : 'Not configured'}</Box>
                            </Container>
                            <Container fitHeight>
                              <Box variant="awsui-key-label">Alert routing</Box>
                              <Box>{teamsRoutingActive ? 'Active for monitoring alerts' : 'Inactive until enabled'}</Box>
                            </Container>
                            <Container fitHeight>
                              <Box variant="awsui-key-label">Last Teams delivery</Box>
                              <Box>
                                {lastTeamsDelivery
                                  ? `${lastTeamsDelivery.status} at ${new Date(lastTeamsDelivery.timestamp).toLocaleString()}`
                                  : 'No Teams delivery recorded yet'}
                              </Box>
                            </Container>
                          </ColumnLayout>
                          <FormField label="Teams webhook URL">
                            <Input
                              value={webhooks?.teams.webhook_url || ''}
                              onChange={({ detail }) =>
                                setWebhooks((current) =>
                                  current
                                    ? {
                                        ...current,
                                        teams: {
                                          ...current.teams,
                                          webhook_url: detail.value,
                                          enabled: Boolean(detail.value.trim()),
                                        },
                                      }
                                    : current,
                                )
                              }
                            />
                          </FormField>
                          <SpaceBetween direction="horizontal" size="xs">
                            <Button onClick={saveTeamsWebhook} loading={saving}>
                              Save Teams webhook
                            </Button>
                            <Button onClick={testTeamsWebhook} loading={saving} disabled={!teamsWebhookConfigured}>
                              Test Teams delivery
                            </Button>
                          </SpaceBetween>
                          {!teamsRoutingActive ? (
                            <Alert type="warning">
                              Teams will not receive monitoring alerts until all three are true: monitoring is enabled, Teams routing is enabled, and a valid Teams webhook link is saved.
                            </Alert>
                          ) : null}
                        </SpaceBetween>
                      </Container>

                      <Container className="widget-shell" header={<Header variant="h2">Category schedules and thresholds</Header>}>
                        <SpaceBetween size="l">
                          {Object.keys(monitoringConfig.categories || {}).map((categoryKey) => (
                            <Container
                              key={categoryKey}
                              className="widget-shell"
                              header={
                                <Header
                                  variant="h3"
                                  actions={
                                    <label style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                                      <input
                                        type="checkbox"
                                        checked={Boolean(monitoringConfig.categories[categoryKey]?.enabled)}
                                        onChange={(event) => updateCategory(categoryKey, { enabled: event.target.checked })}
                                      />
                                      Enabled
                                    </label>
                                  }
                                >
                                  {categoryLabels[categoryKey] || categoryKey}
                                </Header>
                              }
                            >
                              <SpaceBetween size="m">
                                <FormField
                                  label="Run frequency (minutes)"
                                  description={
                                    categoryKey === 'cost'
                                      ? 'Cost Explorer checks are enforced at a minimum of once every 60 minutes to control API spend.'
                                      : undefined
                                  }
                                >
                                  <Input
                                    type="number"
                                    value={String(monitoringConfig.categories[categoryKey]?.frequency_minutes || 0)}
                                    onChange={({ detail }) =>
                                      updateCategory(categoryKey, {
                                        frequency_minutes:
                                          categoryKey === 'cost'
                                            ? Math.max(Number(detail.value || 0), 60)
                                            : Number(detail.value || 0),
                                      })
                                    }
                                  />
                                </FormField>
                                {renderThresholdInputs(categoryKey)}
                              </SpaceBetween>
                            </Container>
                          ))}
                        </SpaceBetween>
                      </Container>

                      <SpaceBetween direction="horizontal" size="xs">
                        <Button variant="primary" onClick={saveMonitoringConfig} loading={saving}>
                          Save monitoring configuration
                        </Button>
                        <Button onClick={runMonitoringNow} loading={saving}>
                          Run full evaluation now (silent)
                        </Button>
                        <Button onClick={applyLowCostPreset} disabled={saving}>
                          Apply low-cost preset
                        </Button>
                        <Button onClick={pauseMonitoring} disabled={saving || !monitoringConfig.enabled}>
                          Pause monitoring now
                        </Button>
                      </SpaceBetween>
                    </SpaceBetween>
                  ),
                },
                {
                  id: 'resolved-incidents',
                  label: `Resolved (${resolvedIncidents.length})`,
                  content: (
                    <Table
                      loading={loading}
                      items={resolvedIncidents}
                      wrapLines
                      columnDefinitions={[
                        { id: 'resolved', header: 'Resolved', cell: (item: MonitoringIncident) => item.resolved_at ? new Date(item.resolved_at).toLocaleString() : '-' },
                        { id: 'severity', header: 'Severity', cell: (item: MonitoringIncident) => severityBadge(item.severity) },
                        { id: 'category', header: 'Category', cell: (item: MonitoringIncident) => categoryLabels[item.category] || item.category },
                        { id: 'account', header: 'AWS account', cell: (item: MonitoringIncident) => item.account_id ? `${item.account_name} (${item.account_id})` : item.account_name },
                        { id: 'issue', header: 'Issue', cell: (item: MonitoringIncident) => item.title },
                        { id: 'first', header: 'First seen', cell: (item: MonitoringIncident) => new Date(item.first_seen_at).toLocaleString() },
                      ]}
                      empty={<Box>No resolved incidents yet.</Box>}
                    />
                  ),
                },
                {
                  id: 'run-history',
                  label: 'Run history',
                  content: (
                    <Table
                      loading={loading}
                      items={runs}
                      columnDefinitions={[
                        { id: 'status', header: 'Status', cell: (item: MonitoringRun) => runStatusBadge(item.status) },
                        {
                          id: 'completed',
                          header: 'Completed',
                          cell: (item: MonitoringRun) =>
                            item.completed_at ? new Date(item.completed_at).toLocaleString() : 'In progress',
                        },
                        { id: 'actor', header: 'Triggered by', cell: (item: MonitoringRun) => item.actor },
                        { id: 'categories', header: 'Categories', cell: (item: MonitoringRun) => item.categories_checked.map((value) => categoryLabels[value] || value).join(', ') },
                        { id: 'accounts', header: 'Accounts', cell: (item: MonitoringRun) => item.accounts_checked.join(', ') },
                        { id: 'findings', header: 'Findings', cell: (item: MonitoringRun) => item.findings_detected },
                        { id: 'new', header: 'New incidents', cell: (item: MonitoringRun) => item.new_incidents },
                        { id: 'notifications', header: 'Teams sent', cell: (item: MonitoringRun) => item.notifications_sent },
                        {
                          id: 'details',
                          header: 'Details',
                          cell: (item: MonitoringRun) =>
                            item.status === 'failed' ? (
                              <Box color="text-status-error">{item.error || 'Monitoring run failed.'}</Box>
                            ) : item.status === 'queued' ? (
                              <Box color="text-body-secondary">Waiting for background execution</Box>
                            ) : item.status === 'running' ? (
                              <Box color="text-body-secondary">Checking configured AWS accounts</Box>
                            ) : (
                              <Box color="text-body-secondary">Run completed</Box>
                            ),
                        },
                      ]}
                      empty={<Box>No monitoring runs recorded yet.</Box>}
                    />
                  ),
                },
                {
                  id: 'delivery-history',
                  label: 'Delivery history',
                  content: (
                    <Table
                      loading={loading}
                      items={history}
                      wrapLines
                      columnDefinitions={[
                        { id: 'timestamp', header: 'Time', cell: (item: NotificationHistoryEntry) => new Date(item.timestamp).toLocaleString() },
                        { id: 'channel', header: 'Channel', cell: (item: NotificationHistoryEntry) => item.channel },
                        { id: 'status', header: 'Status', cell: (item: NotificationHistoryEntry) => <Badge color={item.status === 'sent' ? 'green' : 'red'}>{item.status}</Badge> },
                        { id: 'title', header: 'Title', cell: (item: NotificationHistoryEntry) => item.title },
                        { id: 'target', header: 'Target', cell: (item: NotificationHistoryEntry) => item.target || '-' },
                        { id: 'response', header: 'Response', cell: (item: NotificationHistoryEntry) => item.response || '-' },
                      ]}
                      empty={<Box>No notification deliveries yet.</Box>}
                    />
                  ),
                },
              ]}
            />
          </div>
        </div>
      }
      navigation={<NavigationPanel />}
      navigationOpen={true}
      toolsHide={true}
    />
  );
}

export default AlertsPage;
