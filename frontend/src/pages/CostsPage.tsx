import React from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';

import Badge from '@cloudscape-design/components/badge';
import { NavigationPanel } from '../components/NavigationPanel';

function CostsPage() {
  return (
    <AppLayout
      content={
        <SpaceBetween size="l">
          <Header>Costs</Header>

          {/* Cost Overview */}
          <Container>
            <ColumnLayout columns={4} variant="text-grid">
              <Box>
                <div style={{ fontWeight: 'bold', fontSize: '18px' }}>Total YTD</div>
                <div style={{ fontSize: '24px', color: '#0073bb' }}>$45,230</div>
              </Box>
              <Box>
                <div style={{ fontWeight: 'bold', fontSize: '18px' }}>Monthly Avg</div>
                <div style={{ fontSize: '24px', color: '#0073bb' }}>$3,769</div>
              </Box>
              <Box>
                <div style={{ fontWeight: 'bold', fontSize: '18px' }}>Projected Year-End</div>
                <div style={{ fontSize: '24px', color: '#d32f2f' }}>$45,228</div>
              </Box>
              <Box>
                <div style={{ fontWeight: 'bold', fontSize: '18px' }}>vs Previous Year</div>
                <div style={{ fontSize: '24px', color: '#388e3c' }}>+12.3%</div>
              </Box>
            </ColumnLayout>
          </Container>

          {/* Export Buttons */}
          <Container>
            <SpaceBetween direction="horizontal" size="xs">
              <Button>📥 Export CSV</Button>
              <Button>📥 Export PDF</Button>
              <Button>📥 Export Excel</Button>
            </SpaceBetween>
          </Container>

          {/* Cost Distribution */}
          <ColumnLayout columns={2}>
            <Container>
              <Header>Cost Distribution by Service</Header>
              <SpaceBetween size="xs">
                {['EC2', 'RDS', 'S3', 'Lambda', 'Others'].map((service, idx) => (
                  <div key={idx} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '12px', borderBottom: '1px solid #ddd' }}>
                    <span>{service}</span>
                    <Badge color={idx === 0 ? 'red' : 'blue'}>{[35, 20, 15, 10, 20][idx]}%</Badge>
                  </div>
                ))}
              </SpaceBetween>
            </Container>

            <Container>
              <Header>Month-over-Month Comparison</Header>
              <SpaceBetween size="xs">
                {['March', 'April', 'May'].map((month, idx) => (
                  <div key={idx} style={{ padding: '12px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', borderBottom: '1px solid #ddd' }}>
                    <span>{month}</span>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
                      <div style={{ width: '120px', height: '20px', backgroundColor: '#ddd', borderRadius: '4px', overflow: 'hidden' }}>
                        <div style={{ width: `${[65, 78, 85][idx]}%`, height: '100%', backgroundColor: '#0073bb' }} />
                      </div>
                      <span>${[3450, 3680, 3850][idx]}</span>
                    </div>
                  </div>
                ))}
              </SpaceBetween>
            </Container>
          </ColumnLayout>

          {/* Cost Forecast */}
          <Container>
            <Header>3-Month Forecast</Header>
            <div style={{ padding: '16px', backgroundColor: '#f3f4f6', borderRadius: '4px' }}>
              <div>📈 Projected costs for next 3 months:</div>
              <div style={{ fontSize: '18px', fontWeight: 'bold', marginTop: '8px' }}>June: $3,850 | July: $3,920 | August: $4,010</div>
              <div style={{ marginTop: '8px', color: '#666' }}>Confidence: 87%</div>
            </div>
          </Container>

          {/* Breakdown Table */}
          <Container>
            <Header>Detailed Cost Breakdown</Header>
            <div style={{ overflowX: 'auto' }}>
              <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                <thead>
                  <tr style={{ borderBottom: '2px solid #ddd' }}>
                    <th style={{ padding: '12px', textAlign: 'left' }}>Service</th>
                    <th style={{ padding: '12px', textAlign: 'right' }}>Amount</th>
                    <th style={{ padding: '12px', textAlign: 'right' }}>Percentage</th>
                    <th style={{ padding: '12px', textAlign: 'right' }}>Trend</th>
                  </tr>
                </thead>
                <tbody>
                  {[
                    { service: 'EC2', amount: 1850, pct: 35, trend: -2 },
                    { service: 'RDS', amount: 1050, pct: 20, trend: 5 },
                    { service: 'S3', amount: 790, pct: 15, trend: 3 },
                    { service: 'Lambda', amount: 530, pct: 10, trend: 8 },
                    { service: 'Others', amount: 1050, pct: 20, trend: 1 },
                  ].map((row, idx) => (
                    <tr key={idx} style={{ borderBottom: '1px solid #ddd' }}>
                      <td style={{ padding: '12px' }}>{row.service}</td>
                      <td style={{ padding: '12px', textAlign: 'right' }}>${row.amount}</td>
                      <td style={{ padding: '12px', textAlign: 'right' }}>{row.pct}%</td>
                      <td style={{ padding: '12px', textAlign: 'right' }}>
                        <Badge color={row.trend > 0 ? 'red' : 'green'}>
                          {row.trend > 0 ? '↑' : '↓'} {Math.abs(row.trend)}%
                        </Badge>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Container>
        </SpaceBetween>
      }
      navigation={<NavigationPanel />}
      navigationOpen={true}
      toolsHide={true}
    />
  );
}

export default CostsPage;
