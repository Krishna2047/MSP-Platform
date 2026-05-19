import React, { useState } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Button from '@cloudscape-design/components/button';
import Badge from '@cloudscape-design/components/badge';

import Tabs from '@cloudscape-design/components/tabs';
import { NavigationPanel } from '../components/NavigationPanel';

function AlertsPage() {
  const [alerts] = useState([
    { id: '1', type: 'Cost Spike', title: 'EC2 costs increased 45%', severity: 'High', status: 'New' },
    { id: '2', type: 'Security', title: 'S3 bucket is publicly accessible', severity: 'Critical', status: 'New' },
    { id: '3', type: 'Budget', title: 'Monthly spend exceeded 80%', severity: 'Medium', status: 'Acknowledged' },
  ]);

  const getSeverityColor = (severity: string) => {
    if (severity === 'Critical') return 'red';
    if (severity === 'High') return 'red';
    if (severity === 'Medium') return 'blue';
    return 'grey';
  };

  const getStatusColor = (status: string) => {
    if (status === 'New') return 'red';
    if (status === 'Acknowledged') return 'blue';
    return 'green';
  };

  return (
    <AppLayout
      content={
        <SpaceBetween size="l">
          <Header>Alerts</Header>

          <Container>
            <Tabs
              tabs={[
                {
                  label: 'Active Alerts',
                  id: 'alerts',
                  content: (
                    <SpaceBetween size="m">
                      {alerts.map((alert) => (
                        <div key={alert.id} style={{ padding: "16px", border: "1px solid #ddd", borderRadius: "4px" }}>
                          <SpaceBetween size="xs">
                            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'start' }}>
                              <div>
                                <strong>{alert.title}</strong>
                                <div style={{ fontSize: '13px', color: '#666', marginTop: '4px' }}>
                                  {alert.type}
                                </div>
                              </div>
                              <div style={{ display: 'flex', gap: '8px' }}>
                                <Badge color={getSeverityColor(alert.severity)}>{alert.severity}</Badge>
                                <Badge color={getStatusColor(alert.status)}>{alert.status}</Badge>
                              </div>
                            </div>
                            <SpaceBetween direction="horizontal" size="xs">
                              {alert.status !== 'Resolved' && (
                                <>
                                  <Button>Acknowledge</Button>
                                  <Button>Resolve</Button>
                                </>
                              )}
                              <Button>Dismiss</Button>
                            </SpaceBetween>
                          </SpaceBetween>
                        </div>
                      ))}
                    </SpaceBetween>
                  ),
                },
                {
                  label: 'Alert Rules',
                  id: 'rules',
                  content: (
                    <SpaceBetween size="m">
                      <Button variant="primary">+ Create Alert Rule</Button>
                      <div style={{ padding: "16px", border: "1px solid #ddd", borderRadius: "4px" }}>
                        <SpaceBetween size="xs">
                          <div>
                            <strong>Cost Spike Alert</strong>
                            <div style={{ fontSize: '13px', color: '#666' }}>Trigger: Cost increase &gt; 50%</div>
                          </div>
                          <SpaceBetween direction="horizontal" size="xs">
                            <Button>Edit</Button>
                            <Button>Delete</Button>
                          </SpaceBetween>
                        </SpaceBetween>
                      </div>
                    </SpaceBetween>
                  ),
                },
                {
                  label: 'Integrations',
                  id: 'integrations',
                  content: (
                    <SpaceBetween size="m">
                      <Container>
                        <Header>Notification Channels</Header>
                        <SpaceBetween size="m">
                          <div>
                            <strong>Microsoft Teams</strong>
                            <div style={{ fontSize: '13px', color: '#666' }}>Webhook URL: https://outlook.webhook.office.com/...</div>
                            <div style={{ marginTop: '8px' }}>
                              <Button>Test Webhook</Button>
                            </div>
                          </div>
                          <div>
                            <strong>Slack</strong>
                            <div style={{ fontSize: '13px', color: '#666' }}>Channel: #alerts</div>
                            <div style={{ marginTop: '8px' }}>
                              <Button>Test Webhook</Button>
                            </div>
                          </div>
                        </SpaceBetween>
                      </Container>
                    </SpaceBetween>
                  ),
                },
              ]}
            />
          </Container>
        </SpaceBetween>
      }
      navigation={<NavigationPanel />}
      navigationOpen={true}
      toolsHide={true}
    />
  );
}

export default AlertsPage;
