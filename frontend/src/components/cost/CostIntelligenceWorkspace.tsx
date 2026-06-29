import React, { useEffect, useMemo, useState } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Alert from '@cloudscape-design/components/alert';
import Badge from '@cloudscape-design/components/badge';
import Box from '@cloudscape-design/components/box';
import BreadcrumbGroup from '@cloudscape-design/components/breadcrumb-group';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Modal from '@cloudscape-design/components/modal';
import Multiselect from '@cloudscape-design/components/multiselect';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Spinner from '@cloudscape-design/components/spinner';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import Tabs from '@cloudscape-design/components/tabs';
import Textarea from '@cloudscape-design/components/textarea';
import TokenGroup from '@cloudscape-design/components/token-group';
import { useNavigate } from 'react-router-dom';
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  Brush,
  CartesianGrid,
  Cell,
  ComposedChart,
  Legend,
  Line,
  LineChart,
  Pie,
  PieChart,
  ResponsiveContainer,
  Sankey,
  Scatter,
  ScatterChart,
  Tooltip,
  Treemap,
  XAxis,
  YAxis,
  ZAxis,
} from 'recharts';
import { NavigationPanel } from '../NavigationPanel';
import { defaultCostFilters, useCostAnalytics, useReports, useSavedCostFilters } from '../../hooks/useCostAnalytics';
import type {
  ComparisonItem,
  CostAnalyticsResponse,
  CostFilterState,
  DrilldownResponse,
  DrilldownTableRow,
  DrilldownTreemapNode,
  ForecastPoint,
  ForecastResponse,
  GroupedCostDatum,
  ReportJob,
} from '../../types/cost';
import './cost-intelligence.css';

const COLORS = ['#0f766e', '#2563eb', '#f59e0b', '#dc2626', '#7c3aed', '#059669', '#ea580c', '#4f46e5', '#14b8a6', '#84cc16'];
const EXPORT_FORMATS = ['pdf', 'csv', 'xlsx', 'json'];
const REPORT_TYPES = ['executive-summary', 'cost-analysis', 'budget-report', 'forecast-report', 'anomaly-report', 'optimization-report', 'chargeback-report'];

function toLocalIsoDate(value: Date) {
  const year = value.getFullYear();
  const month = String(value.getMonth() + 1).padStart(2, '0');
  const day = String(value.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}
const CHART_MARGIN = { top: 12, right: 16, bottom: 8, left: 8 };

function formatCurrency(value: number) {
  return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(value || 0);
}

function formatCompactCurrency(value: number) {
  return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', notation: 'compact', maximumFractionDigits: 1 }).format(value || 0);
}

function toDateLabel(iso: string) {
  return new Date(iso).toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
}

function toMonthLabel(iso: string) {
  const normalized = iso.length === 7 ? `${iso}-01` : iso;
  return new Date(normalized).toLocaleDateString('en-US', { month: 'short', year: '2-digit' });
}

function shortenSeriesLabel(label: string) {
  return label
    .replace('Amazon Bedrock Edition', 'Bedrock')
    .replace('Amazon Elastic Compute Cloud', 'EC2')
    .replace('AmazonCloudWatch', 'CloudWatch')
    .replace('Amazon QuickSight', 'QuickSight')
    .replace('Claude ', '')
    .trim();
}

function multiselectOptions(items: string[] | undefined) {
  return (items || []).map((value) => ({ label: value, value }));
}

function resolveSelectedOptions(values: string[], options: Array<{ label: string; value: string }>) {
  const labelMap = new Map(options.map((item) => [item.value, item.label]));
  return values.map((value) => ({ value, label: labelMap.get(value) || value }));
}

function activeFilterTokens(filters: CostFilterState, accountOptions: Array<{ label: string; value: string }> = []) {
  const accountLabelMap = new Map(accountOptions.map((item) => [item.value, item.label]));
  const groups: Array<[string, string[]]> = [
      ['Regions', filters.regions],
      ['Services', filters.services],
      ['Usage', filters.usageTypes],
      ['Record Type', filters.recordTypes],
      ['Project', filters.project],
      ['Environment', filters.environment],
      ['Ownership', filters.ownership],
      ['Type', filters.type],
    ];
  return groups.flatMap(([label, values]) =>
    values.map((value: string) => ({
      label: `${label}: ${value}`,
    })),
  );
}

function mergeActualForecast(analytics?: CostAnalyticsResponse, forecast?: ForecastResponse) {
  const actual = (analytics?.timeseries || []).map((item) => ({ ...item, label: toDateLabel(item.date), periodLabel: toMonthLabel(item.date) }));
  const predicted = (forecast?.points || []).map((item) => ({ ...item, label: toDateLabel(item.date), periodLabel: toMonthLabel(item.date) }));
  return [...actual, ...predicted];
}

function getWaterfall(comparison?: ComparisonItem[]) {
  let running = 0;
  return (comparison || []).slice(0, 10).map((item) => {
    const baseline = running;
    running += item.delta;
    return {
      name: item.name,
      baseline,
      delta: item.delta,
      total: running,
      direction: item.direction,
    };
  });
}

function getHeatmapData(forecast?: ForecastResponse) {
  return (forecast?.series || []).slice(0, 6).flatMap((series, yIndex) =>
    series.points.map((point, xIndex) => ({
      x: xIndex,
      y: yIndex,
      z: point.forecast,
      label: series.group,
      date: toDateLabel(point.date),
    })),
  );
}

function getHeatmapDataFromSeries(series: Array<{ group: string; points: ForecastPoint[] }>) {
  return series.slice(0, 6).flatMap((item, yIndex) =>
    item.points.map((point, xIndex) => ({
      x: xIndex,
      y: yIndex,
      z: point.forecast,
      label: item.group,
      date: toDateLabel(point.date),
    })),
  );
}

function buildFallbackServiceForecast(
  analytics?: CostAnalyticsResponse,
  groupedForecast?: ForecastResponse,
  totalForecast?: ForecastResponse,
) {
  if (groupedForecast?.series?.length) {
    return groupedForecast.series;
  }

  const services = (analytics?.by_service || []).slice(0, 6);
  const totalPredicted = totalForecast?.predicted_total || 0;
  const forecastPoints = totalForecast?.points || [];
  if (!services.length || totalPredicted <= 0 || !forecastPoints.length) {
    return [];
  }

  const totalServiceSpend = services.reduce((sum, item) => sum + item.value, 0) || 1;
  return services.map((service) => {
    const share = service.percentage > 0 ? service.percentage / 100 : service.value / totalServiceSpend;
    const predictedTotal = Number((totalPredicted * share).toFixed(2));
    return {
      group: service.name,
      confidence_score: totalForecast?.confidence_score || totalForecast?.model_metadata?.confidence_score || 0,
      predicted_total: predictedTotal,
      projection_windows: totalForecast?.projection_windows,
      model_metadata: totalForecast?.model_metadata,
      points: forecastPoints.map((point) => ({
        date: point.date,
        forecast: Number((point.forecast * share).toFixed(2)),
        lower: Number((point.lower * share).toFixed(2)),
        upper: Number((point.upper * share).toFixed(2)),
      })),
    };
  });
}

function formatConfidencePercent(value?: number) {
  return `${Math.round((value || 0) * 100)}%`;
}

function formatRootCauseList(rootCauses: Array<{ name: string; cost: number; dimension?: string }>) {
  if (!rootCauses.length) {
    return 'No dominant driver was isolated from grouped spend dimensions.';
  }

  return rootCauses
    .slice(0, 3)
    .map((cause) => `${cause.dimension || 'scope'}: ${cause.name} (${formatCurrency(cause.cost)})`)
    .join(', ');
}

function explainAnomaly(item: {
  actual_cost: number;
  expected_cost: number;
  delta: number;
  growth_percentage: number;
  z_score: number;
  robust_z_score?: number;
  baseline_sample_size?: number;
  root_causes: Array<{ name: string; cost: number; dimension?: string }>;
}) {
  const baselineSummary =
    item.expected_cost <= 0
      ? 'New or unusually concentrated spend appeared where the recent weekday baseline was effectively zero.'
      : `Actual spend landed ${formatCurrency(item.delta)} above the weekday-adjusted baseline, a ${item.growth_percentage.toFixed(0)}% increase.`;
  const signalSummary = `The statistical signal is strong with z-score ${item.z_score.toFixed(2)}${item.robust_z_score !== undefined ? ` and robust z-score ${item.robust_z_score.toFixed(2)}` : ''}.`;
  const sampleSummary = item.baseline_sample_size ? `Baseline sample size: ${item.baseline_sample_size} historical points.` : '';
  const driverSummary = `Likely drivers: ${formatRootCauseList(item.root_causes)}.`;
  return [baselineSummary, signalSummary, sampleSummary, driverSummary].filter(Boolean).join(' ');
}

function getSankeyData(drilldown?: DrilldownResponse) {
  const nodes = (drilldown?.nodes || []).map((node) => ({ name: node.name }));
  const map = new Map(nodes.map((node, index) => [node.name, index]));
  const links = (drilldown?.links || [])
    .filter((link) => map.has(link.source) && map.has(link.target))
    .map((link) => ({
      source: map.get(link.source) as number,
      target: map.get(link.target) as number,
      value: link.value,
    }));
  return { nodes, links };
}

function getTrendTableRows(analytics?: CostAnalyticsResponse) {
  return (analytics?.monthly_timeseries || []).map((item, index, arr) => {
    const previous = arr[index - 1]?.cost || 0;
    const delta = item.cost - previous;
    return {
      date: item.date,
      cost: item.cost,
      previous,
      delta,
      direction: delta > 0 ? 'up' : delta < 0 ? 'down' : 'stable',
    };
  });
}

function getActiveStackedSeries(analytics?: CostAnalyticsResponse) {
  const first = analytics?.stacked_timeseries.service?.[0];
  if (!first) return [];
  return Object.keys(first).filter((key) => key !== 'date');
}

function getForecastSummaryCards(
  forecasts: Array<ForecastResponse | undefined>,
  loadingStates: boolean[],
) {
  return forecasts.map((forecast, index) => ({
    label: `${[7, 30, 90][index]} day forecast`,
    value: formatCompactCurrency(forecast?.predicted_total || 0),
    confidence: Math.round(((forecast?.confidence_score || forecast?.model_metadata?.confidence_score || 0) as number) * 100),
    risk: forecast?.budget_projection.overrun_risk ? 'Budget overrun risk' : 'Within budget',
    isLoading: loadingStates[index],
  }));
}

export function CostIntelligenceWorkspace({ title, landing = 'costs' }: { title: string; landing?: 'costs' | 'dashboard' }) {
  const navigate = useNavigate();
  const { filters, updateFilters } = useSavedCostFilters();
  const [selectedComparison, setSelectedComparison] = useState('service');
  const [selectedDrilldownPath, setSelectedDrilldownPath] = useState<string[]>(['service', 'account', 'region']);
  const [activeTabId, setActiveTabId] = useState('overview');
  const {
    loading,
    error,
    analytics,
    filterOptions,
    forecast7,
    forecast30,
    forecast90,
    serviceForecast,
    anomalies,
    comparison,
    drilldown,
    analyticsState,
    filterOptionsState,
    forecast7State,
    forecast30State,
    forecast90State,
    serviceForecastState,
    anomaliesState,
    comparisonState,
    drilldownState,
  } = useCostAnalytics(filters, selectedComparison, selectedDrilldownPath, activeTabId);
  const { history, createReport } = useReports(activeTabId === 'reporting');

  const [isExportModalVisible, setIsExportModalVisible] = useState(false);
  const [reportName, setReportName] = useState('Executive Cost Intelligence Report');
  const [reportType, setReportType] = useState('executive-summary');
  const [reportFormat, setReportFormat] = useState('pdf');
  const [reportDeliveryChannels, setReportDeliveryChannels] = useState<string[]>([]);
  const [reportScheduleCron, setReportScheduleCron] = useState('');
  const [reportRecipients, setReportRecipients] = useState('');
  const [savedPresets, setSavedPresets] = useState<Array<{ label: string; filters: CostFilterState }>>([]);
  const [drilldownPathLabel, setDrilldownPathLabel] = useState<string[]>(['All spend']);

  useEffect(() => {
    const raw = window.localStorage.getItem('cost-intelligence-presets');
    if (!raw) return;
    try {
      setSavedPresets(JSON.parse(raw));
    } catch {
      setSavedPresets([]);
    }
  }, []);

  const saveCurrentPreset = () => {
    const label = window.prompt('Name this filter preset');
    if (!label) return;
    const next = [...savedPresets, { label, filters }];
    setSavedPresets(next);
    window.localStorage.setItem('cost-intelligence-presets', JSON.stringify(next));
  };

  const mergedForecastSeries = useMemo(() => mergeActualForecast(analytics, forecast30), [analytics, forecast30]);
  const serviceMix = analytics?.by_service || [];
  const comparisonWaterfall = useMemo(() => getWaterfall(comparison?.items), [comparison]);
  const serviceForecastSeries = useMemo(
    () => buildFallbackServiceForecast(analytics, serviceForecast, forecast30),
    [analytics, serviceForecast, forecast30],
  );
  const heatmapData = useMemo(() => getHeatmapDataFromSeries(serviceForecastSeries), [serviceForecastSeries]);
  const sankeyData = useMemo(() => getSankeyData(drilldown), [drilldown]);
  const trendRows = useMemo(() => getTrendTableRows(analytics), [analytics]);
  const stackedKeys = useMemo(() => getActiveStackedSeries(analytics), [analytics]);
  const forecastCards = useMemo(
    () => getForecastSummaryCards(
      [forecast7, forecast30, forecast90],
      [forecast7State.isLoading, forecast30State.isLoading, forecast90State.isLoading],
    ),
    [forecast7, forecast30, forecast90, forecast7State.isLoading, forecast30State.isLoading, forecast90State.isLoading],
  );
  const netBilled = analytics?.summary.net_cost ?? analytics?.summary.total_cost ?? 0;
  const creditsApplied = analytics?.summary.credits_applied ?? 0;
  const showsGrossBeforeCredits = analytics?.summary.cost_basis === 'gross-before-credits';
  const accountOptions = useMemo(
    () => filterOptions?.account_options || multiselectOptions(filterOptions?.accounts),
    [filterOptions],
  );
  const degradedMessages = useMemo(() => {
    return [
      analytics?.diagnostics?.degraded && analytics.diagnostics.message ? `Analytics: ${analytics.diagnostics.message}` : null,
      filterOptions?.diagnostics?.degraded && filterOptions.diagnostics.message ? `Filters: ${filterOptions.diagnostics.message}` : null,
      forecast30?.diagnostics?.degraded && forecast30.diagnostics.message ? `Forecast: ${forecast30.diagnostics.message}` : null,
      anomalies?.diagnostics?.degraded && anomalies.diagnostics.message ? `Anomalies: ${anomalies.diagnostics.message}` : null,
      comparison?.diagnostics?.degraded && comparison.diagnostics.message ? `Comparison: ${comparison.diagnostics.message}` : null,
      drilldown?.diagnostics?.degraded && drilldown.diagnostics.message ? `Drill-down: ${drilldown.diagnostics.message}` : null,
    ].filter(Boolean) as string[];
  }, [analytics, anomalies, comparison, drilldown, filterOptions, forecast30]);

  const updateMulti = (key: keyof CostFilterState, values: string[]) => {
    updateFilters({ ...filters, [key]: values });
  };

  const applyPreset = (presetId: string) => {
    const today = new Date();
    const start = new Date(today);
    if (presetId === 'last-7') start.setDate(today.getDate() - 7);
    if (presetId === 'last-30') start.setDate(today.getDate() - 30);
    if (presetId === 'last-90') start.setDate(today.getDate() - 90);
    if (presetId === 'month-to-date') start.setDate(1);
    updateFilters({
      ...filters,
      startDate: toLocalIsoDate(start),
      endDate: toLocalIsoDate(today),
    });
  };

  const openServiceDrilldown = (service: GroupedCostDatum) => {
    updateFilters({ ...filters, services: [service.name] });
    setDrilldownPathLabel(['All spend', service.name]);
  };

  const exportReport = async () => {
    await createReport.mutateAsync({
      report_name: reportName,
      report_type: reportType,
      output_format: reportFormat,
      filters,
      schedule: reportScheduleCron ? { cron: reportScheduleCron } : {},
      delivery: {
        channels: reportDeliveryChannels,
        to: reportRecipients,
        email: reportRecipients,
      },
    });
    setIsExportModalVisible(false);
    navigate('/reports');
  };

  const reportHistory = history.data || [];
  const tokens = activeFilterTokens(filters, accountOptions);
  const budgetAlert = forecast30?.budget_projection;
  const lastUpdated = analytics?.diagnostics?.generated_at || filterOptions?.diagnostics?.generated_at || '';
  const filterOptionsLoading = filterOptionsState.isLoading && !filterOptions;
  const secondarySectionsRefreshing = [
    filterOptionsState.isFetching,
    forecast30State.isFetching,
    serviceForecastState.isFetching,
    anomaliesState.isFetching,
    comparisonState.isFetching,
    drilldownState.isFetching,
  ].some(Boolean);

  return (
    <AppLayout
      content={
        <SpaceBetween size="l">
          <div className="cost-workspace__hero">
            <div>
              <Header variant="h1">{title}</Header>
              <Box variant="p" color="text-body-secondary">
                Real AWS Cost Explorer analytics with statistical forecasting, anomaly detection, cross-filtered drill-down, and enterprise exports.
              </Box>
              {lastUpdated ? (
                <Box color="text-body-secondary" fontSize="body-s">
                  Last updated {new Date(lastUpdated).toLocaleString()}
                  {secondarySectionsRefreshing ? ' · Refreshing live sections…' : ''}
                </Box>
              ) : null}
              <div className="cost-hero__badges">
                <Badge color="blue">Recharts</Badge>
                <Badge color="green">AWS-backed</Badge>
                <Badge color="blue">1h cost cache</Badge>
                <Badge color="grey">Cron compatible</Badge>
              </div>
            </div>
            <SpaceBetween direction="horizontal" size="xs">
              <Button onClick={() => updateFilters(defaultCostFilters)}>Reset filters</Button>
              <Button onClick={saveCurrentPreset}>Save preset</Button>
              <Button variant="primary" onClick={() => setIsExportModalVisible(true)}>
                Export and schedule
              </Button>
            </SpaceBetween>
          </div>
          <Container className="widget-shell cost-filter-shell">
            <SpaceBetween size="m">
              {filterOptionsLoading ? (
                <Box color="text-body-secondary" fontSize="body-s">
                  Loading filter catalog for the selected account…
                </Box>
              ) : null}
              <div className="cost-grid cost-grid--filters">
                <FormField label="Preset">
                  <Select
                    selectedOption={{ label: 'Quick ranges', value: 'quick' }}
                    options={[
                      ...(filterOptions?.presets || []).map((preset) => ({ label: preset.label, value: preset.id })),
                      ...savedPresets.map((preset) => ({ label: preset.label, value: preset.label })),
                    ]}
                    placeholder="Choose preset"
                    onChange={({ detail }) => {
                      const value = detail.selectedOption.value || '';
                      const custom = savedPresets.find((preset) => preset.label === value);
                      if (custom) {
                        updateFilters(custom.filters);
                        return;
                      }
                      if (value) applyPreset(value);
                    }}
                  />
                </FormField>
                <FormField label="Start date">
                  <input className="cost-native-input" type="date" value={filters.startDate} onChange={(event) => updateFilters({ ...filters, startDate: event.target.value })} />
                </FormField>
                <FormField label="End date">
                  <input className="cost-native-input" type="date" value={filters.endDate} onChange={(event) => updateFilters({ ...filters, endDate: event.target.value })} />
                </FormField>
                <FormField label="Severity">
                  <Select
                    selectedOption={filters.severity ? { label: filters.severity, value: filters.severity } : { label: 'All', value: '' }}
                    options={[{ label: 'All', value: '' }, { label: 'critical', value: 'critical' }, { label: 'high', value: 'high' }, { label: 'medium', value: 'medium' }]}
                    onChange={({ detail }) => updateFilters({ ...filters, severity: detail.selectedOption.value || undefined })}
                  />
                </FormField>
                <FormField label="Regions">
                  <Multiselect selectedOptions={multiselectOptions(filters.regions)} options={multiselectOptions(filterOptions?.regions)} filteringType="auto" disabled={filterOptionsLoading} onChange={({ detail }) => updateMulti('regions', detail.selectedOptions.map((item) => item.value || ''))} />
                </FormField>
                <FormField label="Services">
                  <Multiselect selectedOptions={multiselectOptions(filters.services)} options={multiselectOptions(filterOptions?.services)} filteringType="auto" disabled={filterOptionsLoading} onChange={({ detail }) => updateMulti('services', detail.selectedOptions.map((item) => item.value || ''))} />
                </FormField>
                <FormField label="Usage type">
                  <Multiselect selectedOptions={multiselectOptions(filters.usageTypes)} options={multiselectOptions(filterOptions?.usage_types)} filteringType="auto" disabled={filterOptionsLoading} onChange={({ detail }) => updateMulti('usageTypes', detail.selectedOptions.map((item) => item.value || ''))} />
                </FormField>
                <FormField label="Record type">
                  <Multiselect selectedOptions={multiselectOptions(filters.recordTypes)} options={multiselectOptions(filterOptions?.record_types)} filteringType="auto" disabled={filterOptionsLoading} onChange={({ detail }) => updateMulti('recordTypes', detail.selectedOptions.map((item) => item.value || ''))} />
                </FormField>
                <FormField label="Project">
                  <Multiselect selectedOptions={multiselectOptions(filters.project)} options={multiselectOptions(filterOptions?.project)} filteringType="auto" disabled={filterOptionsLoading} onChange={({ detail }) => updateMulti('project', detail.selectedOptions.map((item) => item.value || ''))} />
                </FormField>
                <FormField label="Environment">
                  <Multiselect selectedOptions={multiselectOptions(filters.environment)} options={multiselectOptions(filterOptions?.environment)} filteringType="auto" disabled={filterOptionsLoading} onChange={({ detail }) => updateMulti('environment', detail.selectedOptions.map((item) => item.value || ''))} />
                </FormField>
                <FormField label="Ownership">
                  <Multiselect selectedOptions={multiselectOptions(filters.ownership)} options={multiselectOptions(filterOptions?.ownership)} filteringType="auto" disabled={filterOptionsLoading} onChange={({ detail }) => updateMulti('ownership', detail.selectedOptions.map((item) => item.value || ''))} />
                </FormField>
                <FormField label="Type">
                  <Multiselect selectedOptions={multiselectOptions(filters.type)} options={multiselectOptions(filterOptions?.type)} filteringType="auto" disabled={filterOptionsLoading} onChange={({ detail }) => updateMulti('type', detail.selectedOptions.map((item) => item.value || ''))} />
                </FormField>
              </div>
              {tokens.length ? <TokenGroup items={tokens} alignment="horizontal" /> : null}
            </SpaceBetween>
          </Container>

          {loading ? (
            <Container>
              <div className="cost-workspace__loading">
                <Spinner size="large" />
                <Box variant="p">Loading AWS billing analytics...</Box>
              </div>
            </Container>
          ) : error ? (
            <Alert type="error" header="Analytics unavailable">
              {error instanceof Error ? error.message : 'Failed to load analytics data.'}
            </Alert>
          ) : !analytics ? (
            <Alert type="warning" header="No billing data">
              No AWS billing data was returned for the selected filters.
            </Alert>
          ) : (
            <>
              {degradedMessages.length ? (
                <Alert type="warning" header="Live billing data is partially unavailable">
                  {degradedMessages.join(' | ')}
                </Alert>
              ) : null}
              {creditsApplied > 0 ? (
                <Alert type="info" header="Credits detected">
                  The primary spend cards are showing gross cloud charges before credits so credited accounts do not appear as zero. Net billed estimate: {formatCurrency(netBilled)} after {formatCurrency(creditsApplied)} in credits and refunds.
                </Alert>
              ) : null}
              <ColumnLayout columns={landing === 'dashboard' ? 4 : 5} variant="text-grid">
                <Container fitHeight className="widget-shell">
                  <Box variant="awsui-key-label">{showsGrossBeforeCredits ? 'Gross cloud spend' : 'Total spend'}</Box>
                  <div className="kpi-value">{formatCompactCurrency(analytics.summary.total_cost)}</div>
                  <Box color="text-body-secondary">
                    {showsGrossBeforeCredits ? `Net billed estimate ${formatCompactCurrency(netBilled)}` : `Cost basis ${analytics.summary.source}`}
                  </Box>
                </Container>
                <Container fitHeight className="widget-shell">
                  <Box variant="awsui-key-label">{creditsApplied > 0 ? 'Credits applied' : 'Average daily'}</Box>
                  <div className="kpi-value">{creditsApplied > 0 ? formatCompactCurrency(creditsApplied) : formatCompactCurrency(analytics.summary.average_daily)}</div>
                  <Box color="text-body-secondary">
                    {creditsApplied > 0 ? `${analytics.summary.period.start} to ${analytics.summary.period.end}` : `${analytics.summary.period.start} to ${analytics.summary.period.end}`}
                  </Box>
                </Container>
                {forecastCards.slice(0, landing === 'dashboard' ? 2 : 3).map((card) => (
                  <Container fitHeight className="widget-shell" key={card.label}>
                    <Box variant="awsui-key-label">{card.label}</Box>
                    {card.isLoading ? <Spinner size="normal" /> : <div className="kpi-value">{card.value}</div>}
                    <Box color="text-body-secondary">{card.isLoading ? 'Loading forecast…' : `${card.risk} · Confidence ${card.confidence}%`}</Box>
                  </Container>
                ))}
                {landing !== 'dashboard' ? (
                  <Container fitHeight className="widget-shell">
                    <Box variant="awsui-key-label">Spend direction</Box>
                    <div className="kpi-value">{formatCompactCurrency(Math.abs(analytics.summary.change.absolute))}</div>
                    <StatusIndicator type={analytics.summary.trend === 'up' ? 'warning' : 'success'}>
                      {analytics.summary.change.direction} {Math.abs(analytics.summary.change.percentage).toFixed(1)}%
                    </StatusIndicator>
                  </Container>
                ) : null}
              </ColumnLayout>

              {anomalies && anomalies.summary.count > 0 ? (
                <Alert type={anomalies.summary.critical > 0 ? 'error' : 'warning'} header="Cost anomalies detected">
                  {anomalies.summary.count} anomalies found. Critical: {anomalies.summary.critical}, high: {anomalies.summary.high}, medium: {anomalies.summary.medium}. These anomalies are triggered when actual spend rises materially above the rolling weekday baseline and the statistical signal is strong enough to separate it from normal fluctuation.
                </Alert>
              ) : null}

              {budgetAlert?.configured && budgetAlert.overrun_risk ? (
                <Alert type="warning" header="Budget overrun risk">
                  The 30-day projection is {formatCurrency(budgetAlert.overrun_amount || 0)} over the configured budget.
                </Alert>
              ) : null}

              <Tabs
                className="cost-tab-shell"
                activeTabId={activeTabId}
                onChange={({ detail }) => setActiveTabId(detail.activeTabId)}
                tabs={[
                  {
                    id: 'overview',
                    label: 'Overview',
                    content: (
                      <div className="cost-grid cost-grid--widgets">
                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Actual vs forecast</Header>}>
                          <div className="chart-shell">
                            <ResponsiveContainer width="100%" height={340}>
                              <AreaChart data={mergedForecastSeries} margin={CHART_MARGIN}>
                                <defs>
                                  <linearGradient id="cost-forecast-band" x1="0" y1="0" x2="0" y2="1">
                                    <stop offset="5%" stopColor="#2563eb" stopOpacity={0.24} />
                                    <stop offset="95%" stopColor="#2563eb" stopOpacity={0.02} />
                                  </linearGradient>
                                </defs>
                                <CartesianGrid strokeDasharray="3 3" />
                                <XAxis dataKey="label" minTickGap={24} />
                                <YAxis tickFormatter={formatCompactCurrency} />
                                <Tooltip formatter={(value: number) => formatCurrency(Number(value))} />
                                <Legend formatter={(value) => shortenSeriesLabel(String(value))} />
                                <Area type="monotone" dataKey="cost" name="Actual" stroke="#0f766e" fill="#99f6e4" animationDuration={550} />
                                <Area type="monotone" dataKey="upper" name="Upper confidence" stroke="#93c5fd" fill="url(#cost-forecast-band)" animationDuration={550} />
                                <Area type="monotone" dataKey="lower" name="Lower confidence" stroke="#bfdbfe" fillOpacity={0} animationDuration={550} />
                                <Line type="monotone" dataKey="forecast" name="Forecast" stroke="#1d4ed8" strokeWidth={3} dot={false} animationDuration={550} />
                                <Brush dataKey="label" height={24} stroke="#2563eb" travellerWidth={10} />
                              </AreaChart>
                            </ResponsiveContainer>
                          </div>
                          <div className="cost-chart-note">Historical spend is shown against the forecast band so you can see where projected cost starts to diverge from the recent baseline.</div>
                        </Container>

                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Service spend breakdown</Header>}>
                          <div className="chart-shell">
                            <ResponsiveContainer width="100%" height={340}>
                              <BarChart data={serviceMix} margin={CHART_MARGIN}>
                                <CartesianGrid strokeDasharray="3 3" />
                                <XAxis dataKey="name" hide />
                                <YAxis tickFormatter={formatCompactCurrency} />
                                <Tooltip formatter={(value: number) => formatCurrency(Number(value))} />
                                <Bar dataKey="value" radius={[8, 8, 0, 0]} onClick={(_, index) => serviceMix[index] ? openServiceDrilldown(serviceMix[index]) : undefined}>
                                  {serviceMix.map((item, index) => (
                                    <Cell key={item.name} fill={COLORS[index % COLORS.length]} />
                                  ))}
                                </Bar>
                              </BarChart>
                            </ResponsiveContainer>
                          </div>
                          <div className="cost-chart-note">Click a bar to drill directly into that service across the rest of the workspace.</div>
                        </Container>

                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Service mix donut</Header>}>
                          <div className="chart-shell">
                            <ResponsiveContainer width="100%" height={340}>
                              <PieChart>
                                <Pie data={serviceMix.map((item) => ({ name: item.name, value: item.value }))} dataKey="value" nameKey="name" innerRadius={80} outerRadius={120} paddingAngle={3} animationDuration={500}>
                                  {serviceMix.map((item, index) => (
                                    <Cell key={item.name} fill={COLORS[index % COLORS.length]} />
                                  ))}
                                </Pie>
                                <Tooltip formatter={(value: number) => formatCurrency(Number(value))} />
                                <Legend formatter={(value) => shortenSeriesLabel(String(value))} />
                              </PieChart>
                            </ResponsiveContainer>
                          </div>
                        </Container>

                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Stacked service trend</Header>}>
                          <div className="chart-shell">
                            <ResponsiveContainer width="100%" height={340}>
                              <BarChart data={analytics.stacked_timeseries.service} margin={CHART_MARGIN}>
                                <CartesianGrid strokeDasharray="3 3" />
                                <XAxis dataKey="date" tickFormatter={toDateLabel} minTickGap={24} />
                                <YAxis tickFormatter={formatCompactCurrency} />
                                <Tooltip formatter={(value: number) => formatCurrency(Number(value))} />
                                <Legend formatter={(value) => shortenSeriesLabel(String(value))} />
                                {stackedKeys.map((key, index) => (
                                  <Bar key={key} dataKey={key} name={shortenSeriesLabel(key)} stackId="service" fill={COLORS[index % COLORS.length]} />
                                ))}
                                <Brush dataKey="date" tickFormatter={toDateLabel} height={24} stroke="#0f766e" />
                              </BarChart>
                            </ResponsiveContainer>
                          </div>
                        </Container>

                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Budget vs actual</Header>}>
                          <div className="chart-shell">
                            <ResponsiveContainer width="100%" height={340}>
                              <BarChart
                                data={[
                                  {
                                    name: 'Budget',
                                    value: analytics.budget_vs_actual.budget_amount || 0,
                                  },
                                  {
                                    name: 'Actual',
                                    value: analytics.budget_vs_actual.actual_total,
                                  },
                                  {
                                    name: 'Budget forecast',
                                    value: analytics.budget_vs_actual.forecasted_budget_spend || forecast30?.predicted_total || 0,
                                  },
                                ]}
                                margin={CHART_MARGIN}
                              >
                                <CartesianGrid strokeDasharray="3 3" />
                                <XAxis dataKey="name" />
                                <YAxis tickFormatter={formatCompactCurrency} />
                                <Tooltip formatter={(value: number) => formatCurrency(Number(value))} />
                                <Bar dataKey="value" fill="#2563eb">
                                  <Cell fill="#94a3b8" />
                                  <Cell fill="#0f766e" />
                                  <Cell fill="#7c3aed" />
                                </Bar>
                              </BarChart>
                            </ResponsiveContainer>
                          </div>
                        </Container>
                      </div>
                    ),
                  },
                  {
                    id: 'forecasting',
                    label: 'Forecasting',
                    content: (
                      <div className="cost-grid cost-grid--widgets">
                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Forecast horizon comparison</Header>}>
                          <ColumnLayout columns={3}>
                            {forecastCards.map((card) => (
                              <Container key={card.label}>
                                <Box variant="awsui-key-label">{card.label}</Box>
                                <div className="kpi-value">{card.value}</div>
                                <Box color="text-body-secondary">Confidence {card.confidence}%</Box>
                                <Box color="text-body-secondary">{card.risk}</Box>
                              </Container>
                            ))}
                          </ColumnLayout>
                        </Container>

                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Forecast by service</Header>}>
                          <div className="chart-shell">
                            {serviceForecastSeries.length > 0 ? (
                              <ResponsiveContainer width="100%" height={340}>
                                <LineChart data={serviceForecastSeries.map((item) => ({ name: shortenSeriesLabel(item.group), predicted_total: item.predicted_total, confidence: item.confidence_score * 100 }))} margin={CHART_MARGIN}>
                                  <CartesianGrid strokeDasharray="3 3" />
                                  <XAxis dataKey="name" hide />
                                  <YAxis tickFormatter={formatCompactCurrency} />
                                  <Tooltip formatter={(value: number, key: string) => (key === 'confidence' ? `${Number(value).toFixed(0)}%` : formatCurrency(Number(value)))} />
                                  <Legend />
                                  <Line type="monotone" dataKey="predicted_total" name="Predicted spend" stroke="#7c3aed" strokeWidth={3} dot={false} />
                                  <Line type="monotone" dataKey="confidence" name="Confidence %" stroke="#f59e0b" strokeDasharray="6 4" />
                                </LineChart>
                              </ResponsiveContainer>
                            ) : (
                              <Box color="text-body-secondary">
                                No grouped service forecast is available for the current filters yet. The forecast engine needs enough recent service-level spend to project by service.
                              </Box>
                            )}
                          </div>
                        </Container>

                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Forecast heatmap</Header>}>
                          <div className="chart-shell">
                            {heatmapData.length > 0 ? (
                              <ResponsiveContainer width="100%" height={340}>
                                <ScatterChart margin={{ top: 18, right: 18, bottom: 18, left: 18 }}>
                                  <CartesianGrid />
                                  <XAxis type="number" dataKey="x" tick={false} />
                                  <YAxis type="number" dataKey="y" tick={false} />
                                  <ZAxis type="number" dataKey="z" range={[140, 480]} />
                                  <Tooltip
                                    formatter={(value: number) => formatCurrency(Number(value))}
                                    labelFormatter={() => ''}
                                    content={({ active, payload }) => {
                                      if (!active || !payload?.length) return null;
                                      const point = payload[0].payload;
                                      return (
                                        <div className="recharts-default-tooltip">
                                          <div style={{ fontWeight: 700 }}>{point.label}</div>
                                          <div>{point.date}</div>
                                          <div>{formatCurrency(point.z)}</div>
                                        </div>
                                      );
                                    }}
                                  />
                                  <Scatter data={heatmapData} fill="#14b8a6" />
                                </ScatterChart>
                              </ResponsiveContainer>
                            ) : (
                              <Box color="text-body-secondary">
                                No heatmap is available because there is not enough service forecast point data for the current time window.
                              </Box>
                            )}
                          </div>
                        </Container>

                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Forecast metadata</Header>}>
                          <Table
                            items={
                              [
                                forecast7?.model_metadata && { horizon: '7 days', ...forecast7.model_metadata },
                                forecast30?.model_metadata && { horizon: '30 days', ...forecast30.model_metadata },
                                forecast90?.model_metadata && { horizon: '90 days', ...forecast90.model_metadata },
                              ].filter(Boolean) as Array<Record<string, string | number>>
                            }
                            columnDefinitions={[
                              { id: 'horizon', header: 'Horizon', cell: (item) => String(item.horizon) },
                              { id: 'method', header: 'Method', cell: (item) => String(item.method) },
                              { id: 'window_days', header: 'Window', cell: (item) => String(item.window_days) },
                              { id: 'daily_average', header: 'Daily Avg', cell: (item) => formatCurrency(Number(item.daily_average)) },
                              { id: 'mape', header: 'MAPE', cell: (item) => `${(Number(item.mape) * 100).toFixed(1)}%` },
                              { id: 'confidence', header: 'Confidence', cell: (item) => formatConfidencePercent(Number(item.confidence_score)) },
                            ]}
                            empty={<Box>No forecast metadata available.</Box>}
                          />
                        </Container>
                      </div>
                    ),
                  },
                  {
                    id: 'anomalies',
                    label: 'Anomaly Detection',
                    content: (
                      <div className="cost-grid cost-grid--widgets">
                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Anomaly scatter</Header>}>
                          <div className="chart-shell">
                            <ResponsiveContainer width="100%" height={340}>
                              <ScatterChart margin={CHART_MARGIN}>
                                <CartesianGrid />
                                <XAxis dataKey="growth_percentage" name="Growth %" />
                                <YAxis dataKey="actual_cost" name="Actual cost" tickFormatter={formatCompactCurrency} />
                                <ZAxis dataKey="delta" range={[80, 320]} />
                                <Tooltip formatter={(value: number) => formatCurrency(Number(value))} />
                                <Scatter data={anomalies?.anomalies || []} fill="#dc2626" />
                              </ScatterChart>
                            </ResponsiveContainer>
                          </div>
                        </Container>

                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Severity timeline</Header>}>
                          <div className="chart-shell">
                            <ResponsiveContainer width="100%" height={340}>
                              <LineChart data={(anomalies?.timeline || []).map((item) => ({ ...item, score: item.severity === 'critical' ? 3 : item.severity === 'high' ? 2 : 1, label: toDateLabel(item.date) }))} margin={CHART_MARGIN}>
                                <CartesianGrid strokeDasharray="3 3" />
                                <XAxis dataKey="label" minTickGap={24} />
                                <YAxis domain={[0, 3]} tickFormatter={(value) => (value === 3 ? 'Critical' : value === 2 ? 'High' : value === 1 ? 'Medium' : '')} />
                                <Tooltip formatter={(value: number) => String(value)} />
                                <Line type="monotone" dataKey="score" stroke="#ef4444" strokeWidth={3} dot={{ r: 4 }} />
                              </LineChart>
                            </ResponsiveContainer>
                          </div>
                        </Container>

                        <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Root cause analysis</Header>}>
                          <Table
                            items={anomalies?.anomalies || []}
                            columnDefinitions={[
                              { id: 'date', header: 'Date', cell: (item) => toDateLabel(item.date) },
                              { id: 'actual', header: 'Actual', cell: (item) => formatCurrency(item.actual_cost) },
                              { id: 'expected', header: 'Expected', cell: (item) => formatCurrency(item.expected_cost) },
                              { id: 'delta', header: 'Delta', cell: (item) => formatCurrency(item.delta) },
                              { id: 'growth', header: 'Growth', cell: (item) => `${item.growth_percentage.toFixed(0)}%` },
                              { id: 'severity', header: 'Severity', cell: (item) => <Badge color={item.severity === 'critical' ? 'red' : item.severity === 'high' ? 'blue' : 'grey'}>{item.severity}</Badge> },
                              { id: 'root', header: 'Top root causes', cell: (item) => formatRootCauseList(item.root_causes) },
                              { id: 'explanation', header: 'Why this is anomalous', cell: (item) => explainAnomaly(item) },
                            ]}
                            empty={<Box>No anomalies found for the current filters.</Box>}
                          />
                        </Container>
                      </div>
                    ),
                  },
                  {
                    id: 'drilldown',
                    label: 'Drill-down and Comparison',
                    content: (
                      <SpaceBetween size="l">
                        <Container>
                          <SpaceBetween size="m">
                            <div className="cost-inline-actions">
                              <BreadcrumbGroup items={drilldownPathLabel.map((text, index) => ({ text, href: `#${index}` }))} />
                              <FormField label="Comparison dimension">
                                <Select
                                  selectedOption={{ label: selectedComparison, value: selectedComparison }}
                                  options={(filterOptions?.comparison_dimensions || ['service']).map((item) => ({ label: item, value: item }))}
                                  onChange={({ detail }) => setSelectedComparison(detail.selectedOption.value || 'service')}
                                />
                              </FormField>
                              <FormField label="Drill-down path">
                                <Multiselect
                                  selectedOptions={selectedDrilldownPath.map((item) => ({ label: item, value: item }))}
                                  options={(filterOptions?.drilldown_dimensions || ['service', 'account', 'region']).map((item) => ({ label: item, value: item }))}
                                  onChange={({ detail }) => {
                                    const next = detail.selectedOptions.map((item) => item.value || '').filter(Boolean).slice(0, 3);
                                    setSelectedDrilldownPath(next.length ? next : ['service', 'account', 'region']);
                                  }}
                                />
                              </FormField>
                            </div>
                          </SpaceBetween>
                        </Container>

                        <div className="cost-grid cost-grid--widgets">
                          <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Treemap</Header>}>
                            <div className="chart-shell">
                              <ResponsiveContainer width="100%" height={340}>
                                <Treemap data={(drilldown?.treemap || []).map((item: DrilldownTreemapNode) => ({ ...item, name: shortenSeriesLabel(item.name) })) as never[]} dataKey="size" aspectRatio={4 / 3} stroke="#fff" fill="#2563eb" />
                              </ResponsiveContainer>
                            </div>
                          </Container>

                          <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Sankey flow</Header>}>
                            <div className="chart-shell">
                              <ResponsiveContainer width="100%" height={340}>
                                <Sankey data={sankeyData} nodePadding={22} link={{ stroke: '#93c5fd' }} />
                              </ResponsiveContainer>
                            </div>
                          </Container>

                          <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Comparison waterfall</Header>}>
                            <div className="chart-shell">
                              <ResponsiveContainer width="100%" height={340}>
                                <ComposedChart data={comparisonWaterfall} margin={CHART_MARGIN}>
                                  <CartesianGrid strokeDasharray="3 3" />
                                  <XAxis dataKey="name" hide />
                                  <YAxis tickFormatter={formatCompactCurrency} />
                                  <Tooltip
                                    formatter={(value: number, name: string) => [
                                      formatCurrency(Number(value)),
                                      name === 'delta' ? 'Change' : name === 'total' ? 'Running total' : name,
                                    ]}
                                  />
                                  <Bar dataKey="baseline" stackId="a" fill="transparent" />
                                  <Bar dataKey="delta" stackId="a" fill="#f59e0b" />
                                  <Line type="monotone" dataKey="total" stroke="#0f172a" strokeWidth={2} />
                                </ComposedChart>
                              </ResponsiveContainer>
                            </div>
                          </Container>

                          <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Comparison table</Header>}>
                            <Table
                              items={comparison?.items || []}
                              columnDefinitions={[
                                { id: 'name', header: 'Dimension', cell: (item: ComparisonItem) => item.name },
                                { id: 'current', header: 'Current', cell: (item: ComparisonItem) => formatCurrency(item.current) },
                                { id: 'previous', header: 'Previous', cell: (item: ComparisonItem) => formatCurrency(item.previous) },
                                { id: 'delta', header: 'Delta', cell: (item: ComparisonItem) => formatCurrency(item.delta) },
                                { id: 'delta_percentage', header: 'Delta %', cell: (item: ComparisonItem) => `${item.delta_percentage.toFixed(1)}%` },
                              ]}
                              empty={<Box>No comparison data available.</Box>}
                            />
                          </Container>

                          <Container fitHeight className="widget-shell widget-shell--resizable" header={<Header variant="h2">Drill-down detail table</Header>}>
                            <Table
                              items={drilldown?.table || []}
                              columnDefinitions={[
                                { id: 'date', header: 'Date', cell: (item: DrilldownTableRow) => toMonthLabel(String(item.date)) },
                                { id: 'service', header: 'Service', cell: (item: DrilldownTableRow) => String(item.service || '-') },
                                { id: 'account', header: 'Account', cell: (item: DrilldownTableRow) => String(item.account || '-') },
                                { id: 'region', header: 'Region', cell: (item: DrilldownTableRow) => String(item.region || '-') },
                                { id: 'cost', header: 'Cost', cell: (item: DrilldownTableRow) => formatCurrency(Number(item.cost)) },
                              ]}
                              empty={<Box>No drill-down rows available.</Box>}
                            />
                          </Container>
                        </div>
                      </SpaceBetween>
                    ),
                  },
                  {
                    id: 'reporting',
                    label: 'Export and Reporting',
                    content: (
                      <div className="cost-grid cost-grid--widgets">
                        <Container fitHeight className="widget-shell" header={<Header variant="h2">Report queue</Header>}>
                          <Table
                            items={reportHistory.slice(0, 8)}
                            columnDefinitions={[
                              { id: 'name', header: 'Name', cell: (item: ReportJob) => item.name },
                              { id: 'type', header: 'Type', cell: (item: ReportJob) => item.type },
                              { id: 'format', header: 'Format', cell: (item: ReportJob) => item.format.toUpperCase() },
                              { id: 'status', header: 'Status', cell: (item: ReportJob) => <Badge color={item.status === 'completed' ? 'green' : item.status === 'failed' ? 'red' : 'blue'}>{item.status}</Badge> },
                              { id: 'summary', header: 'Summary', cell: (item: ReportJob) => item.summary ? `${formatCompactCurrency(item.summary.total_cost)} / ${item.summary.anomaly_count} anomalies` : '-' },
                            ]}
                            empty={<Box>No export jobs yet.</Box>}
                          />
                        </Container>

                        <Container fitHeight className="widget-shell" header={<Header variant="h2">Current export scope</Header>}>
                          <SpaceBetween size="s">
                            <Box variant="awsui-key-label">Report types</Box>
                            <Box>{REPORT_TYPES.join(', ')}</Box>
                            <Box variant="awsui-key-label">Formats</Box>
                            <Box>{EXPORT_FORMATS.join(', ')}</Box>
                            <Box variant="awsui-key-label">Recipients</Box>
                            <Box>{reportRecipients || 'Not set'}</Box>
                            <Box variant="awsui-key-label">Schedule</Box>
                            <Box>{reportScheduleCron || 'Manual generation'}</Box>
                          </SpaceBetween>
                        </Container>

                        <Container fitHeight className="widget-shell" header={<Header variant="h2">Trend snapshot</Header>}>
                          <Table
                            items={trendRows.slice(-6).reverse()}
                            columnDefinitions={[
                              { id: 'date', header: 'Period', cell: (item) => toMonthLabel(item.date) },
                              { id: 'cost', header: 'Actual', cell: (item) => formatCurrency(item.cost) },
                              { id: 'previous', header: 'Previous', cell: (item) => formatCurrency(item.previous) },
                              { id: 'delta', header: 'Delta', cell: (item) => formatCurrency(item.delta) },
                              { id: 'direction', header: 'Direction', cell: (item) => <StatusIndicator type={item.direction === 'up' ? 'warning' : item.direction === 'down' ? 'success' : 'info'}>{item.direction}</StatusIndicator> },
                            ]}
                            empty={<Box>No monthly trend data available.</Box>}
                          />
                        </Container>
                      </div>
                    ),
                  },
                ]}
              />
            </>
          )}

          <Modal
            visible={isExportModalVisible}
            onDismiss={() => setIsExportModalVisible(false)}
            header="Export and reporting"
            footer={
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setIsExportModalVisible(false)}>Cancel</Button>
                <Button variant="primary" onClick={exportReport} loading={createReport.isPending}>
                  Generate report
                </Button>
              </SpaceBetween>
            }
          >
            <SpaceBetween size="m">
              <FormField label="Report name">
                <Input value={reportName} onChange={({ detail }) => setReportName(detail.value)} />
              </FormField>
              <FormField label="Report type">
                <Select selectedOption={{ label: reportType, value: reportType }} options={REPORT_TYPES.map((item) => ({ label: item, value: item }))} onChange={({ detail }) => setReportType(detail.selectedOption.value || 'executive-summary')} />
              </FormField>
              <FormField label="Format">
                <Select selectedOption={{ label: reportFormat, value: reportFormat }} options={EXPORT_FORMATS.map((item) => ({ label: item, value: item }))} onChange={({ detail }) => setReportFormat(detail.selectedOption.value || 'pdf')} />
              </FormField>
              <FormField label="Delivery channels">
                <Multiselect
                  selectedOptions={reportDeliveryChannels.map((item) => ({ label: item, value: item }))}
                  options={['email', 'slack', 'teams'].map((item) => ({ label: item, value: item }))}
                  onChange={({ detail }) => setReportDeliveryChannels(detail.selectedOptions.map((item) => item.value || ''))}
                />
              </FormField>
              <FormField label="Recipients or webhook target">
                <Input value={reportRecipients} onChange={({ detail }) => setReportRecipients(detail.value)} placeholder="user@example.com or channel target" />
              </FormField>
              <FormField label="Schedule cron">
                <Input value={reportScheduleCron} onChange={({ detail }) => setReportScheduleCron(detail.value)} placeholder="0 8 * * 1" />
              </FormField>
              <FormField label="Report scope preview">
                <Textarea readOnly value={JSON.stringify(filters, null, 2)} rows={8} />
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
