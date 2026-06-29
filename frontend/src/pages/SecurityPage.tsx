import React, { useEffect, useMemo, useState } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Alert from '@cloudscape-design/components/alert';
import Badge from '@cloudscape-design/components/badge';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Table from '@cloudscape-design/components/table';
import { NavigationPanel } from '../components/NavigationPanel';
import { apiClient } from '../services/api/apiClient';
import { useAccountStore } from '../store/accountStore';
import type { SecurityInventoryResponse, SecurityInventoryServiceEntry } from '../types/platform';

function statusBadge(status: SecurityInventoryServiceEntry['status']) {
  if (status === 'healthy') return <Badge color="green">Healthy</Badge>;
  if (status === 'warning') return <Badge color="red">Warning</Badge>;
  if (status === 'not_enabled') return <Badge color="blue">Not enabled</Badge>;
  return <Badge color="grey">Access denied</Badge>;
}

function formatNumber(value: number) {
  return new Intl.NumberFormat('en-US').format(value || 0);
}

function ServiceLogo({ icon, name }: { icon: string; name: string }) {
  return (
    <div
      title={name}
      style={{
        width: 44,
        height: 44,
        borderRadius: 12,
        background: 'linear-gradient(135deg, #0f172a 0%, #1d4ed8 100%)',
        color: '#fff',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        fontWeight: 800,
        fontSize: 12,
        letterSpacing: 0.5,
        boxShadow: '0 10px 18px rgba(15, 23, 42, 0.16)',
      }}
    >
      {icon}
    </div>
  );
}

function SecurityPage() {
  const selectedAccount = useAccountStore((state) => state.selectedAccount);
  const [inventory, setInventory] = useState<SecurityInventoryResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState('');

  const loadInventory = async (forceRefresh = false) => {
    if (forceRefresh) {
      setRefreshing(true);
    } else {
      setLoading(true);
    }
    setError('');
    try {
      const result = await apiClient.getSecurityInventory(forceRefresh);
      setInventory(result);
    } catch (err: any) {
      setError(err.message || 'Failed to load security inventory.');
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  };

  useEffect(() => {
    loadInventory().catch(() => undefined);
  }, [selectedAccount?.id]);

  const groupedServices = useMemo(() => {
    const groups = new Map<string, SecurityInventoryServiceEntry[]>();
    for (const service of inventory?.services || []) {
      const current = groups.get(service.category) || [];
      current.push(service);
      groups.set(service.category, current);
    }
    return Array.from(groups.entries());
  }, [inventory]);

  return (
    <AppLayout
      content={
        <div className="platform-page">
          <div className="platform-page__hero">
            <p className="platform-page__eyebrow">Security Inventory</p>
            <h1 className="platform-page__title">Live resource inventory and posture for the selected AWS account</h1>
            <p className="platform-page__description">
              This page reads the currently selected account only, then aggregates IAM, compute, storage, network, database, and security service inventory with posture flags and service coverage notes.
            </p>
            <div className="platform-hero-actions">
              <span className="platform-chip">Selected account: {selectedAccount?.name || 'Customer-POC'}</span>
              <span className="platform-chip">Read-only inventory</span>
              <span className="platform-chip">Short cache for faster reloads</span>
            </div>
          </div>

          {error ? <Alert type="error">{error}</Alert> : null}

          <Alert type="info">
            Current page context: <strong>{selectedAccount?.name || 'Customer-POC'}</strong>
            {selectedAccount?.account_id ? ` (${selectedAccount.account_id})` : ''}. This tab does not use all-account billing scope. It reads only the account selected in the left sidebar.
          </Alert>

          <div className="platform-panel platform-panel--compact">
            <div className="platform-action-bar">
              <div className="platform-section-copy">
                <h2>Refresh selected-account inventory</h2>
                <p>
                  Global services are queried once, regional services are aggregated across enabled regions, and the result is cached briefly so the page stays responsive while remaining accurate.
                </p>
              </div>
              <div className="platform-action-bar__group">
                <Button onClick={() => loadInventory(false)} loading={loading && !refreshing}>
                  Reload
                </Button>
                <Button variant="primary" onClick={() => loadInventory(true)} loading={refreshing}>
                  Refresh live inventory
                </Button>
              </div>
            </div>
          </div>

          <div className="platform-grid platform-grid--metrics">
            <div className="platform-stat-card">
              <div className="platform-stat-card__label">Total resources</div>
              <div className="platform-stat-card__value">{formatNumber(inventory?.summary.total_resources || 0)}</div>
              <div className="platform-stat-card__note">All counted inventory entries across enabled regions.</div>
            </div>
            <div className="platform-stat-card">
              <div className="platform-stat-card__label">Public exposure signals</div>
              <div className="platform-stat-card__value">{formatNumber(inventory?.summary.public_resources || 0)}</div>
              <div className="platform-stat-card__note">Public security groups and public S3 posture findings.</div>
            </div>
            <div className="platform-stat-card">
              <div className="platform-stat-card__label">Unencrypted storage flags</div>
              <div className="platform-stat-card__value">{formatNumber(inventory?.summary.unencrypted_resources || 0)}</div>
              <div className="platform-stat-card__note">Current S3 bucket encryption gaps.</div>
            </div>
            <div className="platform-stat-card">
              <div className="platform-stat-card__label">Missing security services</div>
              <div className="platform-stat-card__value">{formatNumber(inventory?.summary.missing_security_services || 0)}</div>
              <div className="platform-stat-card__note">GuardDuty, Security Hub, Inspector, and Config not enabled.</div>
            </div>
            <div className="platform-stat-card">
              <div className="platform-stat-card__label">Regions scanned</div>
              <div className="platform-stat-card__value">{formatNumber(inventory?.summary.regions_scanned || 0)}</div>
              <div className="platform-stat-card__note">Regional inventory fan-out per selected account.</div>
            </div>
          </div>

          <Container
            header={
              <Header
                variant="h2"
                description="Service cards below are grouped by security domain and highlight count plus posture note."
              >
                Resource inventory overview
              </Header>
            }
          >
            <SpaceBetween size="l">
              {groupedServices.map(([category, services]) => (
                <div key={category}>
                  <Box variant="h3" margin={{ bottom: 's' }}>
                    {category}
                  </Box>
                  <ColumnLayout columns={3} variant="text-grid">
                    {services.map((service) => (
                      <div
                        key={service.key}
                        className="platform-shell-card platform-shell-card--muted"
                        style={{ minHeight: 148 }}
                      >
                        <div style={{ display: 'flex', gap: 14, alignItems: 'flex-start' }}>
                          <ServiceLogo icon={service.icon} name={service.name} />
                          <div style={{ flex: 1 }}>
                            <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12, alignItems: 'center' }}>
                              <Box fontWeight="bold">{service.name}</Box>
                              {statusBadge(service.status)}
                            </div>
                            <div style={{ marginTop: 8, fontSize: 28, fontWeight: 800, color: 'var(--app-text)' }}>
                              {formatNumber(service.count)}
                            </div>
                            <div style={{ marginTop: 8, color: 'var(--app-text-muted)', lineHeight: 1.5 }}>
                              {service.note}
                            </div>
                          </div>
                        </div>
                      </div>
                    ))}
                  </ColumnLayout>
                </div>
              ))}
            </SpaceBetween>
          </Container>

          <Container
            header={
              <Header
                variant="h2"
                description="Use this table when you need an audit-style view of all inventory counts, status, and regional scope."
              >
                Detailed security inventory
              </Header>
            }
          >
            <Table
              loading={loading}
              wrapLines
              items={inventory?.services || []}
              columnDefinitions={[
                {
                  id: 'service',
                  header: 'Service',
                  cell: (item) => (
                    <div style={{ display: 'flex', gap: 12, alignItems: 'center' }}>
                      <ServiceLogo icon={item.icon} name={item.name} />
                      <div>
                        <div style={{ fontWeight: 700 }}>{item.name}</div>
                        <div style={{ color: 'var(--app-text-muted)', fontSize: 12 }}>{item.category}</div>
                      </div>
                    </div>
                  ),
                },
                {
                  id: 'count',
                  header: 'Count',
                  cell: (item) => formatNumber(item.count),
                },
                {
                  id: 'status',
                  header: 'Status',
                  cell: (item) => statusBadge(item.status),
                },
                {
                  id: 'regions',
                  header: 'Region scope',
                  cell: (item) => (item.regions?.length ? `${item.regions.length} region(s)` : 'Global / account-wide'),
                },
                {
                  id: 'note',
                  header: 'Security note',
                  cell: (item) => item.note,
                },
              ]}
              empty={
                <Box color="text-body-secondary" textAlign="center">
                  No security inventory loaded yet.
                </Box>
              }
            />
          </Container>

          {inventory?.warnings?.length ? (
            <Alert type="warning">
              <SpaceBetween size="xs">
                <Box fontWeight="bold">Some services could not be inspected fully</Box>
                {inventory.warnings.slice(0, 12).map((warning) => (
                  <Box key={warning}>{warning}</Box>
                ))}
              </SpaceBetween>
            </Alert>
          ) : null}

          {inventory ? (
            <Alert type="success">
              Inventory generated for account <strong>{inventory.account_name}</strong> ({inventory.account_id}) at{' '}
              {new Date(inventory.generated_at).toLocaleString()}. Cache mode: {inventory.cache?.status || 'live'}.
            </Alert>
          ) : null}
        </div>
      }
      navigation={<NavigationPanel />}
      toolsHide
    />
  );
}

export default SecurityPage;
