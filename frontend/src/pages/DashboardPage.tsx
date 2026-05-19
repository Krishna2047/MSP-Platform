import React, { useEffect, useState } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Box from '@cloudscape-design/components/box';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Badge from '@cloudscape-design/components/badge';
import Spinner from '@cloudscape-design/components/spinner';
import Button from '@cloudscape-design/components/button';
import DateRangePickerComponent from '@cloudscape-design/components/date-range-picker';
import { NavigationPanel } from '../components/NavigationPanel';
import { BarChart, LineChart, PieChart } from 'react-charts-library';

/**
 * Dashboard Page - Real-time AWS cost analytics and insights
 *
 * Displays:
 * - KPI cards with current costs and trends
 * - Monthly cost trend line chart
 * - Cost breakdown by service (pie chart)
 * - Cost breakdown by account (bar chart)
 * - Cost anomalies and recommendations
 */
function DashboardPage() {
  const [loading, setLoading] = useState(true);
  const [kpiData, setKpiData] = useState({
    total_cost: 0,
    average_monthly: 0,
    month_over_month_change: 0,
    trend: 'stable',
    period_start: '',
    period_end: '',
  });

  const [monthlyCosts, setMonthlyCosts] = useState({
    data: [],
    total: 0,
    average: 0,
    trend: 'stable'
  });

  const [costsByService, setCostsByService] = useState({
    services: [],
    total: 0
  });

  const [costsByAccount, setCostsByAccount] = useState({
    accounts: [],
    total: 0
  });

  const [dateRange, setDateRange] = useState({
    start: new Date(new Date().setDate(new Date().getDate() - 30)).toISOString().split('T')[0],
    end: new Date().toISOString().split('T')[0]
  });

  // Fetch cost data
  const fetchCostData = async () => {
    try {
      setLoading(true);

      // Fetch summary (KPIs)
      const summaryRes = await fetch(`/api/costs/summary?start_date=${dateRange.start}&end_date=${dateRange.end}`, {
        headers: { Authorization: `Bearer ${localStorage.getItem('idToken')}` }
      });
      const summaryData = await summaryRes.json();

      if (summaryData.success) {
        const summary = summaryData.data.summary;
        setKpiData({
          total_cost: summary.total_cost,
          average_monthly: summary.average_monthly,
          month_over_month_change: summary.month_over_month_change,
          trend: summary.trend,
          period_start: summary.period.start,
          period_end: summary.period.end,
        });

        // Set chart data
        setMonthlyCosts({
          data: summaryData.data.monthly_costs.monthly_data,
          total: summaryData.data.monthly_costs.total,
          average: summaryData.data.monthly_costs.average,
          trend: summaryData.data.monthly_costs.trend
        });

        setCostsByService(summaryData.data.costs_by_service);
        setCostsByAccount(summaryData.data.costs_by_account);
      }
    } catch (error) {
      console.error('Failed to fetch cost data:', error);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchCostData();
  }, [dateRange]);

  const handleRefresh = () => {
    fetchCostData();
  };

  const trendColor = kpiData.trend === 'up' ? '#d32f2f' : '#388e3c';
  const trendArrow = kpiData.trend === 'up' ? '↑' : '↓';

  return (
    <AppLayout
      content={
        <SpaceBetween size="l">
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <Header>AWS Cost & Service Dashboard</Header>
            <Button onClick={handleRefresh} loading={loading}>
              Refresh Data
            </Button>
          </div>

          {/* Date Range Filter */}
          <Container>
            <div style={{ display: 'flex', gap: '12px', alignItems: 'center' }}>
              <label style={{ fontWeight: '500', minWidth: '100px' }}>Date Range:</label>
              <input
                type="date"
                value={dateRange.start}
                onChange={(e) => setDateRange({ ...dateRange, start: e.target.value })}
                style={{ padding: '8px', border: '1px solid #ccc', borderRadius: '4px' }}
              />
              <span style={{ color: '#666' }}>to</span>
              <input
                type="date"
                value={dateRange.end}
                onChange={(e) => setDateRange({ ...dateRange, end: e.target.value })}
                style={{ padding: '8px', border: '1px solid #ccc', borderRadius: '4px' }}
              />
            </div>
          </Container>

          {loading ? (
            <Container>
              <div style={{ textAlign: 'center', padding: '60px' }}>
                <Spinner />
                <div style={{ marginTop: '12px' }}>Loading cost data...</div>
              </div>
            </Container>
          ) : (
            <>
              {/* KPI Cards Row */}
              <Container>
                <ColumnLayout columns={5} variant="text-grid">
                  {/* Total Cost */}
                  <Box>
                    <div style={{ textAlign: 'center', padding: '20px' }}>
                      <div style={{ fontSize: '28px', fontWeight: 'bold' }}>
                        ${kpiData.total_cost.toFixed(2)}
                      </div>
                      <div style={{ color: trendColor, fontSize: '14px' }}>
                        {trendArrow} {Math.abs(kpiData.month_over_month_change).toFixed(1)}% vs last month
                      </div>
                      <div style={{ fontSize: '12px', color: '#666' }}>Total Cost</div>
                    </div>
                  </Box>

                  {/* Average Monthly */}
                  <Box>
                    <div style={{ textAlign: 'center', padding: '20px' }}>
                      <div style={{ fontSize: '28px', fontWeight: 'bold' }}>
                        ${kpiData.average_monthly.toFixed(2)}
                      </div>
                      <div style={{ fontSize: '12px', color: '#666' }}>Avg per Month</div>
                      <div style={{ fontSize: '12px', color: '#666' }}>({monthlyCosts.data.length} months)</div>
                    </div>
                  </Box>

                  {/* Top Service */}
                  <Box>
                    <div style={{ textAlign: 'center', padding: '20px' }}>
                      <div style={{ fontSize: '14px', fontWeight: 'bold', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                        {costsByService.services.length > 0 ? costsByService.services[0].service : 'N/A'}
                      </div>
                      <div style={{ fontSize: '20px', fontWeight: 'bold' }}>
                        ${costsByService.services.length > 0 ? costsByService.services[0].cost.toFixed(2) : '0'}
                      </div>
                      <div style={{ fontSize: '12px', color: '#666' }}>Top Service</div>
                    </div>
                  </Box>

                  {/* Number of Accounts */}
                  <Box>
                    <div style={{ textAlign: 'center', padding: '20px' }}>
                      <div style={{ fontSize: '28px', fontWeight: 'bold' }}>
                        {costsByAccount.accounts.length}
                      </div>
                      <div style={{ fontSize: '12px', color: '#666' }}>AWS Accounts</div>
                      <div style={{ fontSize: '12px', color: '#666' }}>Being Monitored</div>
                    </div>
                  </Box>

                  {/* Number of Services */}
                  <Box>
                    <div style={{ textAlign: 'center', padding: '20px' }}>
                      <div style={{ fontSize: '28px', fontWeight: 'bold' }}>
                        {costsByService.services.length}
                      </div>
                      <div style={{ fontSize: '12px', color: '#666' }}>Services</div>
                      <div style={{ fontSize: '12px', color: '#666' }}>With Activity</div>
                    </div>
                  </Box>
                </ColumnLayout>
              </Container>

              {/* Monthly Trend Chart */}
              <Container>
                <Header>Monthly Cost Trend</Header>
                <div style={{ padding: '20px', backgroundColor: '#f3f4f6', borderRadius: '4px', height: '400px', position: 'relative' }}>
                  {monthlyCosts.data.length > 0 ? (
                    <svg viewBox="0 0 800 350" style={{ width: '100%', height: '100%' }}>
                      {/* Simple bar chart visualization */}
                      {monthlyCosts.data.map((item, idx) => {
                        const maxCost = Math.max(...monthlyCosts.data.map((d: any) => d.cost));
                        const barHeight = (item.cost / maxCost) * 250;
                        const barWidth = 60;
                        const gap = 20;
                        const x = 50 + idx * (barWidth + gap);
                        const y = 300 - barHeight;

                        return (
                          <g key={idx}>
                            <rect x={x} y={y} width={barWidth} height={barHeight} fill="#5B7DEE" rx="4" />
                            <text
                              x={x + barWidth / 2}
                              y={320}
                              textAnchor="middle"
                              fontSize="10"
                              fill="#333"
                            >
                              {new Date(item.date).toLocaleDateString('en-US', { month: 'short', day: '2-digit' })}
                            </text>
                            <text
                              x={x + barWidth / 2}
                              y={y - 5}
                              textAnchor="middle"
                              fontSize="10"
                              fill="#333"
                              fontWeight="bold"
                            >
                              ${item.cost.toFixed(0)}
                            </text>
                          </g>
                        );
                      })}
                    </svg>
                  ) : (
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', height: '100%' }}>
                      <span style={{ color: '#666' }}>No cost data available</span>
                    </div>
                  )}
                </div>
              </Container>

              {/* Two Column Layout: Service Costs & Account Costs */}
              <ColumnLayout columns={2}>
                {/* Cost by Service */}
                <Container>
                  <Header>Cost by Service (Top {costsByService.services.length})</Header>
                  <SpaceBetween size="xs">
                    {costsByService.services.length > 0 ? (
                      costsByService.services.map((service: any, idx: number) => (
                        <div key={idx} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '12px', borderBottom: '1px solid #ddd' }}>
                          <div style={{ flex: 1, minWidth: 0 }}>
                            <div style={{ fontWeight: '500', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                              {service.service}
                            </div>
                            <div style={{ fontSize: '12px', color: '#666' }}>
                              {service.percentage}%
                            </div>
                          </div>
                          <div style={{ fontWeight: 'bold', minWidth: '80px', textAlign: 'right' }}>
                            ${service.cost.toFixed(2)}
                          </div>
                        </div>
                      ))
                    ) : (
                      <div style={{ padding: '12px', color: '#666' }}>No service cost data</div>
                    )}
                  </SpaceBetween>
                  {costsByService.total > 0 && (
                    <div style={{ padding: '12px', borderTop: '2px solid #ddd', fontWeight: 'bold' }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                        <span>Total Services Cost</span>
                        <span>${costsByService.total.toFixed(2)}</span>
                      </div>
                    </div>
                  )}
                </Container>

                {/* Cost by Account */}
                <Container>
                  <Header>Cost by Account</Header>
                  <SpaceBetween size="xs">
                    {costsByAccount.accounts.length > 0 ? (
                      costsByAccount.accounts.map((account: any, idx: number) => (
                        <div key={idx} style={{ padding: '12px', border: '1px solid #ddd', borderRadius: '4px', backgroundColor: '#f9f9f9' }}>
                          <SpaceBetween size="xs">
                            <div style={{ fontWeight: '600' }}>{account.account_name}</div>
                            <div style={{ fontSize: '12px', color: '#666' }}>ID: {account.account_id}</div>
                            <div style={{ fontSize: '18px', fontWeight: 'bold', color: '#5B7DEE' }}>
                              ${account.cost.toFixed(2)}
                            </div>
                          </SpaceBetween>
                        </div>
                      ))
                    ) : (
                      <div style={{ padding: '12px', color: '#666' }}>No account cost data</div>
                    )}
                  </SpaceBetween>
                  {costsByAccount.total > 0 && (
                    <div style={{ padding: '12px', borderTop: '2px solid #ddd', fontWeight: 'bold', marginTop: '8px' }}>
                      <div style={{ display: 'flex', justifyContent: 'space-between' }}>
                        <span>Total Accounts Cost</span>
                        <span>${costsByAccount.total.toFixed(2)}</span>
                      </div>
                    </div>
                  )}
                </Container>
              </ColumnLayout>

              {/* Cost Optimization Recommendations */}
              <Container>
                <Header>Cost Optimization Opportunities</Header>
                <SpaceBetween size="m">
                  {kpiData.trend === 'up' && (
                    <div style={{ padding: '16px', border: '2px solid #d32f2f', borderRadius: '4px', backgroundColor: '#fff3f3' }}>
                      <SpaceBetween size="xs">
                        <div style={{ fontWeight: 'bold', color: '#d32f2f' }}>⚠️ Cost Trending Up</div>
                        <div style={{ fontSize: '13px' }}>Your costs have increased {Math.abs(kpiData.month_over_month_change).toFixed(1)}% compared to the previous month.</div>
                        <div style={{ fontSize: '12px', color: '#666' }}>Review recent infrastructure changes and consider optimization strategies.</div>
                      </SpaceBetween>
                    </div>
                  )}

                  {costsByService.services.length > 0 && (
                    <div style={{ padding: '16px', border: '1px solid #ddd', borderRadius: '4px' }}>
                      <SpaceBetween size="xs">
                        <div style={{ fontWeight: 'bold' }}>💡 Review Top Service: {costsByService.services[0].service}</div>
                        <div style={{ fontSize: '13px' }}>Represents {costsByService.services[0].percentage}% of total costs.</div>
                        <div style={{ fontSize: '12px', color: '#666' }}>Consider using Reserved Instances or Savings Plans to optimize.</div>
                      </SpaceBetween>
                    </div>
                  )}

                  <div style={{ padding: '16px', border: '1px solid #ddd', borderRadius: '4px' }}>
                    <SpaceBetween size="xs">
                      <div style={{ fontWeight: 'bold' }}>🔍 Analyze Cost Anomalies</div>
                      <div style={{ fontSize: '13px' }}>Use CloudWatch alarms to detect unexpected cost spikes automatically.</div>
                      <Badge color="blue">AI Recommendation</Badge>
                    </SpaceBetween>
                  </div>
                </SpaceBetween>
              </Container>
            </>
          )}
        </SpaceBetween>
      }
      navigation={<NavigationPanel />}
      navigationOpen={true}
      toolsHide={true}
    />
  );
}

export default DashboardPage;
