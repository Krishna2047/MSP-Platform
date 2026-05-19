import React, { useState } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Button from '@cloudscape-design/components/button';
import Modal from '@cloudscape-design/components/modal';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import Box from '@cloudscape-design/components/box';
import Badge from '@cloudscape-design/components/badge';

import { NavigationPanel } from '../components/NavigationPanel';

function ReportsPage() {
  const [showModal, setShowModal] = useState(false);
  const [reportName, setReportName] = useState('');

  const reports = [
    { name: 'May 2026 Cost Report', type: 'Cost Analysis', format: 'PDF', created: '2026-05-15', status: 'completed' },
    { name: 'Weekly Cost Summary', type: 'Executive', format: 'Email', created: '2026-05-10', status: 'scheduled' },
  ];

  return (
    <AppLayout
      content={
        <SpaceBetween size="l">
          <Header>Reports</Header>

          {/* Create Report Button */}
          <Container>
            <Button variant="primary" onClick={() => setShowModal(true)}>
              + Create New Report
            </Button>
          </Container>

          {/* Reports List */}
          <Container>
            <Header>Your Reports</Header>
            <SpaceBetween size="m">
              {reports.map((report, idx) => (
                <div key={idx} style={{ padding: "16px", border: "1px solid #ddd", borderRadius: "4px" }}>
                  <SpaceBetween size="xs">
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                      <div>
                        <strong>{report.name}</strong>
                        <div style={{ fontSize: '13px', color: '#666' }}>
                          {report.type} • {report.format} • {report.created}
                        </div>
                      </div>
                      <Badge color={report.status === 'completed' ? 'green' : 'blue'}>{report.status}</Badge>
                    </div>
                    <SpaceBetween direction="horizontal" size="xs">
                      <Button>Download</Button>
                      <Button>Delete</Button>
                    </SpaceBetween>
                  </SpaceBetween>
                </div>
              ))}
            </SpaceBetween>
          </Container>

          {/* Create Report Modal */}
          <Modal
            onDismiss={() => setShowModal(false)}
            visible={showModal}
            header="Create New Report"
            footer={
              <Box float="right">
                <SpaceBetween direction="horizontal" size="xs">
                  <Button onClick={() => setShowModal(false)} variant="link">
                    Cancel
                  </Button>
                  <Button variant="primary">Generate Report</Button>
                </SpaceBetween>
              </Box>
            }
          >
            <SpaceBetween size="m">
              <FormField label="Report Name">
                <Input
                  placeholder="e.g., May 2026 Cost Analysis"
                  value={reportName}
                  onChange={(e) => setReportName(e.detail.value)}
                />
              </FormField>

              <FormField label="Report Type">
                <select style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid #ddd' }}>
                  <option>Cost Analysis</option>
                  <option>Optimization</option>
                  <option>Security</option>
                  <option>Executive Summary</option>
                </select>
              </FormField>

              <FormField label="Format">
                <select style={{ width: '100%', padding: '8px', borderRadius: '4px', border: '1px solid #ddd' }}>
                  <option>PDF</option>
                  <option>CSV</option>
                  <option>Excel</option>
                  <option>Email</option>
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

export default ReportsPage;
