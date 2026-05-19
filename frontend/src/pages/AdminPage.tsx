import React, { useState } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Tabs from '@cloudscape-design/components/tabs';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Button from '@cloudscape-design/components/button';
import Modal from '@cloudscape-design/components/modal';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import Box from '@cloudscape-design/components/box';
import Badge from '@cloudscape-design/components/badge';

import { NavigationPanel } from '../components/NavigationPanel';

function AdminPage() {
  const [showUserModal, setShowUserModal] = useState(false);
  const [userEmail, setUserEmail] = useState('');

  const users = [
    { name: 'John Admin', email: 'john@example.com', role: 'Admin', status: 'Active' },
    { name: 'Sarah Analyst', email: 'sarah@example.com', role: 'Analyst', status: 'Active' },
  ];

  const accounts = [
    { name: 'Production', id: '123456789012', region: 'us-east-1', status: 'Connected' },
  ];

  return (
    <AppLayout
      content={
        <SpaceBetween size="l">
          <Header>Administration</Header>

          <Container>
            <Tabs
              tabs={[
                {
                  label: 'Users',
                  id: 'users',
                  content: (
                    <SpaceBetween size="m">
                      <Button variant="primary" onClick={() => setShowUserModal(true)}>
                        + Add User
                      </Button>

                      {users.map((user, idx) => (
                        <div key={idx} style={{ padding: "16px", border: "1px solid #ddd", borderRadius: "4px" }}>
                          <SpaceBetween size="xs">
                            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                              <div>
                                <strong>{user.name}</strong>
                                <div style={{ fontSize: '13px', color: '#666' }}>{user.email}</div>
                              </div>
                              <div style={{ display: 'flex', gap: '8px' }}>
                                <Badge>{user.role}</Badge>
                                <Badge color="green">{user.status}</Badge>
                              </div>
                            </div>
                            <SpaceBetween direction="horizontal" size="xs">
                              <Button>Edit</Button>
                              <Button>Remove</Button>
                            </SpaceBetween>
                          </SpaceBetween>
                        </div>
                      ))}
                    </SpaceBetween>
                  ),
                },
                {
                  label: 'AWS Accounts',
                  id: 'accounts',
                  content: (
                    <SpaceBetween size="m">
                      <Button variant="primary">+ Connect Account</Button>

                      {accounts.map((account, idx) => (
                        <div key={idx} style={{ padding: "16px", border: "1px solid #ddd", borderRadius: "4px" }}>
                          <SpaceBetween size="xs">
                            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                              <div>
                                <strong>{account.name}</strong>
                                <div style={{ fontSize: '13px', color: '#666' }}>
                                  {account.id} • {account.region}
                                </div>
                              </div>
                              <Badge color="green">{account.status}</Badge>
                            </div>
                            <SpaceBetween direction="horizontal" size="xs">
                              <Button>Test</Button>
                              <Button>Remove</Button>
                            </SpaceBetween>
                          </SpaceBetween>
                        </div>
                      ))}
                    </SpaceBetween>
                  ),
                },
                {
                  label: 'Webhooks',
                  id: 'webhooks',
                  content: (
                    <SpaceBetween size="m">
                      <div style={{ padding: "16px", border: "1px solid #ddd", borderRadius: "4px" }}>
                        <SpaceBetween size="m">
                          <div>
                            <strong>Microsoft Teams</strong>
                            <FormField label="Webhook URL">
                              <Input placeholder="https://outlook.webhook.office.com/..." value="" onChange={() => {}} />
                            </FormField>
                            <Button>Test Connection</Button>
                          </div>
                        </SpaceBetween>
                      </div>
                      <div style={{ padding: "16px", border: "1px solid #ddd", borderRadius: "4px" }}>
                        <SpaceBetween size="m">
                          <div>
                            <strong>Slack</strong>
                            <FormField label="Webhook URL">
                              <Input placeholder="https://hooks.slack.com/services/..." value="" onChange={() => {}} />
                            </FormField>
                            <Button>Test Connection</Button>
                          </div>
                        </SpaceBetween>
                      </div>
                    </SpaceBetween>
                  ),
                },
                {
                  label: 'Settings',
                  id: 'settings',
                  content: (
                    <SpaceBetween size="m">
                      <div style={{ padding: "16px", border: "1px solid #ddd", borderRadius: "4px" }}>
                        <SpaceBetween size="m">
                          <FormField label="Alert Email">
                            <Input placeholder="alerts@example.com" value="" onChange={() => {}} />
                          </FormField>

                          <FormField label="Report Frequency">
                            <select style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid #ddd' }}>
                              <option>Daily</option>
                              <option>Weekly</option>
                              <option>Monthly</option>
                            </select>
                          </FormField>

                          <label>
                            <input type="checkbox" defaultChecked /> Enable 24/7 monitoring alerts
                          </label>
                          <label>
                            <input type="checkbox" defaultChecked /> Send cost anomaly notifications
                          </label>

                          <Button variant="primary">Save Changes</Button>
                        </SpaceBetween>
                      </div>
                    </SpaceBetween>
                  ),
                },
              ]}
            />
          </Container>

          {/* Add User Modal */}
          <Modal
            onDismiss={() => setShowUserModal(false)}
            visible={showUserModal}
            header="Add User"
            footer={
              <Box float="right">
                <SpaceBetween direction="horizontal" size="xs">
                  <Button onClick={() => setShowUserModal(false)} variant="link">
                    Cancel
                  </Button>
                  <Button variant="primary">Send Invite</Button>
                </SpaceBetween>
              </Box>
            }
          >
            <SpaceBetween size="m">
              <FormField label="Email Address">
                <Input
                  placeholder="user@example.com"
                  value={userEmail}
                  onChange={(e) => setUserEmail(e.detail.value)}
                />
              </FormField>

              <FormField label="Role">
                <select style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid #ddd' }}>
                  <option>Admin</option>
                  <option>Analyst</option>
                  <option>Viewer</option>
                </select>
              </FormField>
            </SpaceBetween>
          </Modal>
        </SpaceBetween>
      }
      navigation={<NavigationPanel />}
      navigationOpen={true}
      toolsHide={true}
    />
  );
}

export default AdminPage;
