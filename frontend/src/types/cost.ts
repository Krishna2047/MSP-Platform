export interface CostFilterState {
  startDate: string;
  endDate: string;
  accounts: string[];
  regions: string[];
  services: string[];
  usageTypes: string[];
  recordTypes: string[];
  project: string[];
  environment: string[];
  ownership: string[];
  type: string[];
  team: string[];
  costCenter: string[];
  severity?: string;
}

export interface CostFilterOptions {
  accounts: string[];
  account_options?: Array<{ value: string; label: string }>;
  regions: string[];
  services: string[];
  usage_types: string[];
  record_types: string[];
  project: string[];
  environment: string[];
  ownership: string[];
  type: string[];
  team: string[];
  cost_center: string[];
  presets: Array<{ id: string; label: string }>;
  comparison_dimensions: string[];
  drilldown_dimensions: string[];
  diagnostics?: {
    source: string;
    degraded: boolean;
    message?: string | null;
    error_code?: string | null;
    generated_at?: string;
  };
}

export interface CostSummary {
  total_cost: number;
  net_cost?: number;
  credits_applied?: number;
  cost_basis?: 'gross-before-credits' | 'filtered-selection';
  average_daily: number;
  trend: 'up' | 'down' | 'stable';
  period: { start: string; end: string };
  source: string;
  change: {
    absolute: number;
    percentage: number;
    direction: 'up' | 'down' | 'stable';
  };
  budget: {
    configured: boolean;
    name?: string;
    amount?: number;
    unit?: string;
    time_unit?: string;
    actual_spend?: number;
    forecasted_spend?: number | null;
  };
}

export interface CostTimeseriesPoint {
  date: string;
  cost: number;
  usage_quantity: number;
}

export interface GroupedCostDatum {
  name: string;
  value: number;
  percentage: number;
}

export interface StackedTimeseriesDatum {
  date: string;
  [key: string]: string | number;
}

export interface CostAnalyticsResponse {
  summary: CostSummary;
  timeseries: CostTimeseriesPoint[];
  monthly_timeseries: CostTimeseriesPoint[];
  stacked_timeseries: {
    service: StackedTimeseriesDatum[];
    account: StackedTimeseriesDatum[];
    region: StackedTimeseriesDatum[];
  };
  by_service: GroupedCostDatum[];
  by_account: GroupedCostDatum[];
  by_region: GroupedCostDatum[];
  by_usage_type: GroupedCostDatum[];
  by_record_type: GroupedCostDatum[];
  by_environment: GroupedCostDatum[];
  by_team: GroupedCostDatum[];
  budget_vs_actual: {
    budget_amount?: number | null;
    actual_total: number;
    net_total?: number;
    credits_applied?: number;
    forecasted_budget_spend?: number | null;
    variance?: number | null;
  };
  insights: Array<{
    title: string;
    value: { name: string; value: number; percentage?: number };
  }>;
  diagnostics?: CostFilterOptions['diagnostics'];
}

export interface ForecastPoint {
  date: string;
  forecast: number;
  lower: number;
  upper: number;
}

export interface ForecastResponse {
  source: string;
  forecast_horizon_days: number;
  confidence_score?: number;
  predicted_total: number;
  aws_total_forecast?: number | null;
  aws_forecast_meta?: {
    mean_value: number;
    prediction_interval_lower_bound: number;
    prediction_interval_upper_bound: number;
  } | null;
  projection_windows?: {
    '7d': number;
    '30d': number;
    '90d': number;
    yearly_projection: number;
  };
  model_metadata?: {
    method: string;
    window_days: number;
    daily_average: number;
    trend_slope: number;
    weekly_seasonality_strength: number;
    mape: number;
    confidence_score: number;
  };
  budget_projection: {
    configured: boolean;
    budget_name?: string;
    budget_amount?: number;
    predicted_total?: number;
    overrun_amount?: number;
    overrun_risk?: boolean;
    variance_percentage?: number;
  };
  points?: ForecastPoint[];
  group_by?: string;
  series?: Array<{
    group: string;
    confidence_score: number;
    predicted_total: number;
    projection_windows?: {
      '7d': number;
      '30d': number;
      '90d': number;
      yearly_projection: number;
    };
    model_metadata?: ForecastResponse['model_metadata'];
    points: ForecastPoint[];
  }>;
  diagnostics?: CostFilterOptions['diagnostics'];
}

export interface CostAnomaly {
  date: string;
  actual_cost: number;
  expected_cost: number;
  delta: number;
  growth_percentage: number;
  z_score: number;
  robust_z_score?: number;
  severity: 'critical' | 'high' | 'medium';
  confidence_score: number;
  baseline_sample_size?: number;
  root_causes: Array<{ name: string; cost: number; dimension?: string }>;
}

export interface AnomalyResponse {
  source: string;
  summary: {
    count: number;
    critical: number;
    high: number;
    medium: number;
    baseline_average: number;
  };
  timeline: Array<{ date: string; severity: string; delta: number }>;
  anomalies: CostAnomaly[];
  diagnostics?: CostFilterOptions['diagnostics'];
}

export interface ComparisonItem {
  name: string;
  current: number;
  previous: number;
  delta: number;
  delta_percentage: number;
  direction: 'up' | 'down' | 'stable';
}

export interface ComparisonResponse {
  compare_by: string;
  current_period: { start: string; end: string };
  previous_period: { start: string; end: string };
  items: ComparisonItem[];
  waterfall: Array<{
    name: string;
    baseline: number;
    delta: number;
    total: number;
    direction: 'up' | 'down' | 'stable';
  }>;
  summary: {
    current_total: number;
    previous_total: number;
    delta_total: number;
  };
  diagnostics?: CostFilterOptions['diagnostics'];
}

export interface DrilldownNode {
  name: string;
  value: number;
}

export interface DrilldownLink {
  source: string;
  target: string;
  value: number;
}

export interface DrilldownTreemapNode {
  name: string;
  children: Array<{ name: string; size: number }>;
}

export interface DrilldownTableRow {
  date: string;
  cost: number;
  [key: string]: string | number;
}

export interface DrilldownResponse {
  path: string[];
  nodes: DrilldownNode[];
  links: DrilldownLink[];
  treemap: DrilldownTreemapNode[];
  table: DrilldownTableRow[];
  breadcrumbs: Array<{ id: string; label: string }>;
  diagnostics?: CostFilterOptions['diagnostics'];
}

export interface ReportJob {
  id: string;
  name: string;
  type: string;
  format: string;
  status: 'queued' | 'running' | 'completed' | 'failed';
  created_at: string;
  completed_at?: string;
  file_path?: string | null;
  download_url?: string | null;
  s3_key?: string | null;
  size_bytes?: number;
  error?: string | null;
  summary?: {
    total_cost: number;
    forecast_30d: number;
    anomaly_count: number;
  } | null;
  filters: Record<string, unknown>;
  schedule: Record<string, unknown>;
  delivery: Record<string, unknown>;
}
