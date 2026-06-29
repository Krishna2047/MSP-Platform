import type { Account } from './index';

export interface AdminUser {
  id: string;
  name: string;
  email: string;
  role: string;
  status: string;
  last_login?: string | null;
  created_at?: string;
}

export interface PlatformWebhookSettings {
  teams: {
    enabled: boolean;
    webhook_url: string;
    events: string[];
  };
  slack: {
    enabled: boolean;
    webhook_url: string;
    channel: string;
    events: string[];
  };
  custom: Array<Record<string, unknown>>;
}

export interface PlatformSettings {
  alert_email: string;
  report_frequency: string;
  enable_24_7_monitoring: boolean;
  send_cost_anomaly_notifications: boolean;
  auto_remediation_idle_resources: boolean;
  dark_mode: string;
  timezone: string;
  currency: string;
}

export interface AuditLogEntry {
  id: string;
  timestamp: string;
  user: string;
  action: string;
  details: string;
}

export interface AdminBootstrapResponse {
  users: AdminUser[];
  accounts: Account[];
  webhooks: PlatformWebhookSettings;
  settings: PlatformSettings;
  audit_logs: AuditLogEntry[];
  generated_at: string;
  source: string;
}

export interface InfracostEstimateResponse {
  provider: string;
  resource_count: number;
  total_monthly_cost: number;
  resources: Array<{
    type: string;
    name: string;
    category: string;
    monthly_cost: number;
  }>;
  recommendations: string[];
  analysis_id?: string;
}

export interface InfracostComparisonResponse {
  provider: string;
  current_total: number;
  proposed_total: number;
  cost_delta: number;
  current_resources: Array<Record<string, unknown>>;
  proposed_resources: Array<Record<string, unknown>>;
}

export interface IacAnalysisResource {
  provider: string;
  source_path: string;
  resource_type: string;
  name: string;
  region: string;
  service: string;
  environment: string;
  team: string;
  project: string;
  properties: Record<string, unknown>;
  estimated_monthly_cost: number;
  estimated_daily_cost: number;
  estimated_yearly_cost: number;
  pricing_source: string;
  optimization_notes: string[];
}

export interface IacArchitectureNode {
  id: string;
  label: string;
  service: string;
  resource_type: string;
  provider: string;
  region: string;
  group: string;
  monthly_cost: number;
  pricing_source: string;
  security_severity: string;
  security_flags: string[];
  source_path: string;
  environment: string;
  team: string;
  project: string;
}

export interface IacArchitectureEdge {
  source: string;
  target: string;
  relationship: string;
}

export interface IacArchitecturePayload {
  nodes: IacArchitectureNode[];
  edges: IacArchitectureEdge[];
  service_overlays: Array<{ name: string; value: number; group: string }>;
  stats: {
    node_count: number;
    edge_count: number;
    high_risk_nodes: number;
    monthly_cost: number;
  };
  mermaid: string;
  svg: string;
}

export interface IacAnalysisResponse {
  analysis_id: string;
  project_name: string;
  uploaded_filename: string;
  template_path?: string | null;
  created_at: string;
  assumptions: Record<string, unknown>;
  file_inventory: Array<{ path: string; size: number }>;
  resource_count: number;
  resources: IacAnalysisResource[];
  summary: {
    total_monthly_cost: number;
    total_daily_cost: number;
    total_yearly_cost: number;
    by_service: Array<{ name: string; value: number }>;
    by_region: Array<{ name: string; value: number }>;
    by_environment: Array<{ name: string; value: number }>;
    by_team: Array<{ name: string; value: number }>;
  };
  architecture: IacArchitecturePayload;
  project_types: string[];
  optimization_recommendations: string[];
  reports?: Record<string, string>;
}

export interface InfrastructureUploadTarget {
  url: string;
  method: 'PUT';
  headers: Record<string, string>;
  key: string;
}

export interface InfrastructureUploadSession {
  job_id: string;
  analysis_id: string;
  expires_in_seconds: number;
  project_upload: InfrastructureUploadTarget;
  template_upload?: InfrastructureUploadTarget | null;
  max_project_bytes: number;
  max_template_bytes: number;
}

export interface InfrastructureAnalysisJob {
  job_id: string;
  analysis_id: string;
  status: 'upload_pending' | 'queued' | 'running' | 'completed' | 'failed';
  progress: number;
  message?: string | null;
  error?: string | null;
  created_at: string;
  updated_at: string;
  completed_at?: string | null;
  uploaded_filename?: string;
  template_filename?: string | null;
  source_url?: string | null;
  summary?: IacAnalysisResponse['summary'];
}

export interface IacSimulationResponse {
  analysis_id: string;
  scenario: Record<string, unknown>;
  simulated_total_monthly_cost: number;
  baseline_total_monthly_cost: number;
  delta: number;
  resources: Array<IacAnalysisResource & { simulated_monthly_cost: number }>;
}

export interface AlertRule {
  id: string;
  name: string;
  type: string;
  threshold?: number | null;
  severity?: string;
  channels: string[];
  enabled: boolean;
  created_at: string;
}

export interface NotificationHistoryEntry {
  id: string;
  timestamp: string;
  channel: string;
  target: string;
  title: string;
  message: string;
  status: string;
  response: string;
  source: string;
}

export interface MonitoringCategoryConfig {
  enabled: boolean;
  frequency_minutes: number;
  thresholds: Record<string, number>;
}

export interface MonitoringConfig {
  enabled: boolean;
  selected_accounts: string[];
  suppression_minutes: number;
  auto_resolve_after_minutes: number;
  teams: {
    enabled: boolean;
    minimum_severity: string;
  };
  categories: Record<string, MonitoringCategoryConfig>;
}

export interface MonitoringIncident {
  id: string;
  fingerprint: string;
  status: 'active' | 'resolved';
  category: string;
  alert_type: string;
  severity: string;
  account_name: string;
  account_key: string;
  account_id: string;
  region: string;
  resource_id: string;
  resource_type: string;
  title: string;
  message: string;
  recommended_action: string;
  metric_value?: number | null;
  detected_at: string;
  first_seen_at: string;
  last_seen_at: string;
  resolved_at?: string | null;
  last_notified_at?: string | null;
  occurrence_count: number;
  dashboard_link?: string;
  context?: Record<string, unknown>;
}

export interface MonitoringRun {
  id: string;
  status?: 'queued' | 'running' | 'completed' | 'failed';
  started_at: string;
  completed_at?: string | null;
  actor: string;
  categories_checked: string[];
  accounts_checked: string[];
  findings_detected: number;
  new_incidents: number;
  updated_incidents: number;
  resolved_incidents: number;
  notifications_sent: number;
  error?: string | null;
  updated_at?: string;
}

export interface SecurityInventoryServiceEntry {
  key: string;
  name: string;
  icon: string;
  category: string;
  count: number;
  status: 'healthy' | 'warning' | 'not_enabled' | 'access_denied';
  note: string;
  regions?: string[];
  public_count?: number;
  unencrypted_count?: number;
  enabled_count?: number;
  issues?: string[];
}

export interface SecurityInventoryResponse {
  account_name: string;
  account_id: string;
  generated_at: string;
  regions: string[];
  summary: {
    total_resources: number;
    public_resources: number;
    unencrypted_resources: number;
    missing_security_services: number;
    inaccessible_services: number;
    regions_scanned: number;
    warning_count: number;
  };
  services: SecurityInventoryServiceEntry[];
  warnings: string[];
  policy_note: string;
  cache?: {
    status: string;
    ttl_seconds: number;
  };
}

export interface MonitoringSummary {
  active_total: number;
  resolved_total: number;
  critical_active: number;
  high_active: number;
  medium_active: number;
  last_run?: MonitoringRun | null;
  worker_status?: MonitoringWorkerStatus | null;
  coverage_accounts?: MonitoringCoverageAccount[] | null;
}

export interface MonitoringWorkerStatus {
  status: 'healthy' | 'stale' | 'offline' | 'unknown';
  status_label: string;
  status_reason: string;
  expected_interval_minutes: number;
  age_seconds?: number | null;
  last_heartbeat_at?: string | null;
  worker_type?: string;
  hostname?: string;
  instance_id?: string;
  instance_name?: string;
  availability_zone?: string;
  region?: string;
  private_ip?: string;
  public_ip?: string;
  app_root?: string;
  python_bin?: string;
  command?: string;
}

export interface MonitoringCoverageFeature {
  available: boolean;
  note?: string;
  checked_at?: string;
}

export interface MonitoringCoverageAccount {
  account_key: string;
  account_name: string;
  account_id?: string;
  status: 'full' | 'partial' | 'baseline' | 'limited' | 'unknown';
  status_label: string;
  status_reason: string;
  available_features: number;
  total_features: number;
  updated_at?: string;
  features: Record<string, MonitoringCoverageFeature>;
}

export interface BillingSyncRun {
  id: string;
  type: string;
  run_date: string;
  status: string;
  inserted_records: number;
  updated_records: number;
  account_count: number;
  service_count: number;
  completed_at: string;
}

export interface BillingConsolidatedRow {
  month: string;
  first_half_billing: number;
  first_half_cutoff: string;
  second_half_billing: number;
  second_half_cutoff: string;
  total: number;
  accounts_synced: number;
}

export interface BillingAccountRow {
  date: string;
  month: string;
  account_name: string;
  account_id: string;
  aws_service: string;
  daily_cost: number;
  month_total: number;
  running_total: number;
  notes: string;
}

export interface BillingPreviewResponse {
  period: { start: string; end: string };
  summary: {
    total_cost: number;
    account_count: number;
    service_count: number;
    record_count: number;
  };
  consolidated_rows: BillingConsolidatedRow[];
  account_rows: BillingAccountRow[];
  account_totals: Array<{ account_name: string; total: number }>;
  sync_runs: BillingSyncRun[];
  schedules: Record<string, string>;
}

export interface BillingReportJob {
  id: string;
  name: string;
  type: string;
  format: string;
  status: 'queued' | 'running' | 'completed' | 'failed';
  created_at: string;
  started_at?: string;
  updated_at?: string;
  completed_at?: string;
  progress_pct?: number;
  status_message?: string;
  estimated_completion_at?: string | null;
  file_path?: string | null;
  size_bytes?: number;
  error?: string | null;
  filters: Record<string, unknown>;
  schedule: Record<string, unknown>;
  delivery: Record<string, unknown>;
  scope_mode?: string;
}
