import React, { useMemo, useState } from 'react';
import AppLayout from '@cloudscape-design/components/app-layout';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Pagination from '@cloudscape-design/components/pagination';
import ProgressBar from '@cloudscape-design/components/progress-bar';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Table from '@cloudscape-design/components/table';
import Badge from '@cloudscape-design/components/badge';
import Select from '@cloudscape-design/components/select';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import { NavigationPanel } from '../components/NavigationPanel';
import { useBillingAutomation } from '../hooks/useCostAnalytics';
import { useAccountStore } from '../store/accountStore';
import { apiClient } from '../services/api/apiClient';
import type { BillingAccountRow, BillingConsolidatedRow, BillingReportJob } from '../types/platform';

function toLocalIsoDate(value: Date) {
  const year = value.getFullYear();
  const month = String(value.getMonth() + 1).padStart(2, '0');
  const day = String(value.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

const CRON_HELP = {
  daily: {
    label: 'Daily billing sync',
    description: 'Pulls the latest daily billing data into the platform.',
    example: '0 2 * * * runs every day at 02:00.',
  },
  midmonth: {
    label: 'Mid-month consolidation',
    description: 'Builds the 1st to 14th billing rollup for the current month.',
    example: '10 2 14 * * runs at 02:10 on the 14th of every month.',
  },
  monthEnd: {
    label: 'Month-end consolidation',
    description: 'Builds the 15th to month-end billing rollup.',
    example: '20 2 28-31 * * runs at 02:20 on the last possible month-end days.',
  },
  report: {
    label: 'Automatic report generation',
    description: 'Creates a fresh billing workbook on a recurring schedule.',
    example: '30 2 * * 1 runs every Monday at 02:30.',
  },
};

type TimeParts = {
  hour: string;
  minute: string;
};

type ScheduleEditorState = {
  time: TimeParts;
  weekday?: string;
  rawCron?: string;
  custom: boolean;
};

const HOUR_12_OPTIONS = Array.from({ length: 12 }, (_, index) => {
  const hour = index + 1;
  return {
    label: hour.toString(),
    value: hour.toString(),
  };
});

const MERIDIEM_OPTIONS = [
  { label: 'AM', value: 'AM' },
  { label: 'PM', value: 'PM' },
];

const MINUTE_OPTIONS = Array.from({ length: 12 }, (_, step) => {
  const minute = step * 5;
  return {
    label: minute.toString().padStart(2, '0'),
    value: minute.toString(),
  };
});

const WEEKDAY_OPTIONS = [
  { label: 'Sunday', value: '0' },
  { label: 'Monday', value: '1' },
  { label: 'Tuesday', value: '2' },
  { label: 'Wednesday', value: '3' },
  { label: 'Thursday', value: '4' },
  { label: 'Friday', value: '5' },
  { label: 'Saturday', value: '6' },
];

const DEFAULT_DAILY_EDITOR: ScheduleEditorState = {
  time: { hour: '2', minute: '0' },
  custom: false,
};

const DEFAULT_MID_EDITOR: ScheduleEditorState = {
  time: { hour: '2', minute: '10' },
  custom: false,
};

const DEFAULT_MONTH_END_EDITOR: ScheduleEditorState = {
  time: { hour: '2', minute: '20' },
  custom: false,
};

const DEFAULT_REPORT_EDITOR: ScheduleEditorState = {
  time: { hour: '2', minute: '30' },
  weekday: '1',
  custom: false,
};

const REPORT_PREVIEW_PAGE_SIZE_OPTIONS = [
  { label: '20 rows', value: '20' },
  { label: '50 rows', value: '50' },
  { label: '100 rows', value: '100' },
];

function parseCronParts(cron: string) {
  const trimmed = cron.trim();
  const parts = trimmed.split(/\s+/);
  if (parts.length !== 5) return null;
  return parts;
}

function parseDailyCron(cron: string): ScheduleEditorState {
  const parts = parseCronParts(cron);
  if (!parts) return { ...DEFAULT_DAILY_EDITOR, rawCron: cron, custom: Boolean(cron) };
  const [minute, hour, dayOfMonth, month, dayOfWeek] = parts;
  if (dayOfMonth === '*' && month === '*' && dayOfWeek === '*') {
    return {
      time: { hour, minute },
      custom: false,
    };
  }
  return { ...DEFAULT_DAILY_EDITOR, rawCron: cron, custom: true };
}

function parseMidmonthCron(cron: string): ScheduleEditorState {
  const parts = parseCronParts(cron);
  if (!parts) return { ...DEFAULT_MID_EDITOR, rawCron: cron, custom: Boolean(cron) };
  const [minute, hour, dayOfMonth, month, dayOfWeek] = parts;
  if (dayOfMonth === '14' && month === '*' && dayOfWeek === '*') {
    return {
      time: { hour, minute },
      custom: false,
    };
  }
  return { ...DEFAULT_MID_EDITOR, rawCron: cron, custom: true };
}

function parseMonthEndCron(cron: string): ScheduleEditorState {
  const parts = parseCronParts(cron);
  if (!parts) return { ...DEFAULT_MONTH_END_EDITOR, rawCron: cron, custom: Boolean(cron) };
  const [minute, hour, dayOfMonth, month, dayOfWeek] = parts;
  if (dayOfMonth === '28-31' && month === '*' && dayOfWeek === '*') {
    return {
      time: { hour, minute },
      custom: false,
    };
  }
  return { ...DEFAULT_MONTH_END_EDITOR, rawCron: cron, custom: true };
}

function parseReportCron(cron: string): ScheduleEditorState {
  const parts = parseCronParts(cron);
  if (!parts) return { ...DEFAULT_REPORT_EDITOR, rawCron: cron, custom: Boolean(cron) };
  const [minute, hour, dayOfMonth, month, dayOfWeek] = parts;
  if (dayOfMonth === '*' && month === '*') {
    return {
      time: { hour, minute },
      weekday: dayOfWeek,
      custom: false,
    };
  }
  return { ...DEFAULT_REPORT_EDITOR, rawCron: cron, custom: true };
}

function buildTimeLabel(time: TimeParts) {
  const hour24 = Number(time.hour || '0');
  const minute = (time.minute || '0').padStart(2, '0');
  const meridiem = hour24 >= 12 ? 'PM' : 'AM';
  const hour12 = hour24 % 12 === 0 ? 12 : hour24 % 12;
  return `${hour12}:${minute} ${meridiem}`;
}

function buildDailyCron(editor: ScheduleEditorState) {
  return editor.custom && editor.rawCron ? editor.rawCron : `${editor.time.minute} ${editor.time.hour} * * *`;
}

function buildMidmonthCron(editor: ScheduleEditorState) {
  return editor.custom && editor.rawCron ? editor.rawCron : `${editor.time.minute} ${editor.time.hour} 14 * *`;
}

function buildMonthEndCron(editor: ScheduleEditorState) {
  return editor.custom && editor.rawCron ? editor.rawCron : `${editor.time.minute} ${editor.time.hour} 28-31 * *`;
}

function buildReportCron(editor: ScheduleEditorState) {
  return editor.custom && editor.rawCron ? editor.rawCron : `${editor.time.minute} ${editor.time.hour} * * ${editor.weekday || '1'}`;
}

function updateEditorTime(editor: ScheduleEditorState, patch: Partial<TimeParts>): ScheduleEditorState {
  return {
    ...editor,
    time: {
      ...editor.time,
      ...patch,
    },
    custom: false,
  };
}

function getHour12Value(time: TimeParts) {
  const hour24 = Number(time.hour || '0');
  const hour12 = hour24 % 12 === 0 ? 12 : hour24 % 12;
  return hour12.toString();
}

function getMeridiemValue(time: TimeParts) {
  return Number(time.hour || '0') >= 12 ? 'PM' : 'AM';
}

function updateEditorHour12(editor: ScheduleEditorState, hour12: string): ScheduleEditorState {
  const currentHour = Number(editor.time.hour || '0');
  const isPm = currentHour >= 12;
  const normalizedHour12 = Math.min(Math.max(Number(hour12 || '12'), 1), 12);
  let hour24 = normalizedHour12 % 12;
  if (isPm) {
    hour24 += 12;
  }
  return updateEditorTime(editor, { hour: hour24.toString() });
}

function updateEditorMeridiem(editor: ScheduleEditorState, meridiem: string): ScheduleEditorState {
  const currentHour = Number(editor.time.hour || '0');
  const hour12 = currentHour % 12 === 0 ? 12 : currentHour % 12;
  let hour24 = hour12 % 12;
  if (meridiem === 'PM') {
    hour24 += 12;
  }
  return updateEditorTime(editor, { hour: hour24.toString() });
}

function ReportsPage() {
  const today = new Date();
  const effectiveStartDate = today.getDate() === 1
    ? new Date(today.getFullYear(), today.getMonth() - 1, 1)
    : new Date(today.getFullYear(), today.getMonth(), 1);
  const monthStart = toLocalIsoDate(effectiveStartDate);
  const todayIso = toLocalIsoDate(today);

  const [startDate, setStartDate] = useState(monthStart);
  const [endDate, setEndDate] = useState(todayIso);
  const [reportName, setReportName] = useState('AWS Billing Automation Report');
  const [outputFormat, setOutputFormat] = useState('xlsx');
  const [dailySchedule, setDailySchedule] = useState<ScheduleEditorState>(DEFAULT_DAILY_EDITOR);
  const [midSchedule, setMidSchedule] = useState<ScheduleEditorState>(DEFAULT_MID_EDITOR);
  const [monthEndSchedule, setMonthEndSchedule] = useState<ScheduleEditorState>(DEFAULT_MONTH_END_EDITOR);
  const [reportSchedule, setReportSchedule] = useState<ScheduleEditorState>(DEFAULT_REPORT_EDITOR);
  const [downloadingReportId, setDownloadingReportId] = useState<string | null>(null);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [previewPageSize, setPreviewPageSize] = useState(20);
  const [previewCurrentPage, setPreviewCurrentPage] = useState(1);
  const [reportStatusNow, setReportStatusNow] = useState(() => Date.now());

  const { preview, history, schedules, runSync, createReport, updateSchedules } = useBillingAutomation(startDate, endDate);

  const previewSummary = preview.data?.summary;
  const billingHistory = history.data || [];
  const actionError =
    (createReport.error as Error)?.message ||
    (runSync.error as Error)?.message ||
    (updateSchedules.error as Error)?.message;
  const pageError =
    actionError ||
    (history.error as Error)?.message ||
    (schedules.error as Error)?.message;
  const previewError = !actionError ? (preview.error as Error)?.message : '';

  React.useEffect(() => {
    if (schedules.data) {
      setDailySchedule(parseDailyCron(schedules.data.daily_sync_cron || ''));
      setMidSchedule(parseMidmonthCron(schedules.data.midmonth_consolidation_cron || ''));
      setMonthEndSchedule(parseMonthEndCron(schedules.data.month_end_consolidation_cron || ''));
      setReportSchedule(parseReportCron(schedules.data.report_generation_cron || ''));
    }
  }, [schedules.data]);

  const historyStatus = (status: BillingReportJob['status']) =>
    status === 'completed' ? 'green' : status === 'failed' ? 'red' : 'blue';

  const topAccounts = useMemo(() => preview.data?.account_totals?.slice(0, 6) || [], [preview.data]);
  const latestCompletedReport = useMemo(
    () => billingHistory.find((job) => job.status === 'completed'),
    [billingHistory],
  );
  const latestFailedReport = useMemo(
    () => billingHistory.find((job) => job.status === 'failed'),
    [billingHistory],
  );
  const activeReportJob = useMemo(
    () => billingHistory.find((job) => job.status === 'running' || job.status === 'queued'),
    [billingHistory],
  );
  const currentGeneratingReport = useMemo(() => {
    const newestCreatedJobId = createReport.data?.id;
    if (newestCreatedJobId) {
      return billingHistory.find((job) => job.id === newestCreatedJobId) || createReport.data;
    }
    return activeReportJob || null;
  }, [activeReportJob, billingHistory, createReport.data]);
  const previewRows = preview.data?.account_rows || [];
  const previewPagesCount = Math.max(1, Math.ceil(previewRows.length / previewPageSize));
  const normalizedPreviewCurrentPage = Math.min(previewCurrentPage, previewPagesCount);
  const paginatedPreviewRows = useMemo(() => {
    const startIndex = (normalizedPreviewCurrentPage - 1) * previewPageSize;
    return previewRows.slice(startIndex, startIndex + previewPageSize);
  }, [normalizedPreviewCurrentPage, previewPageSize, previewRows]);

  React.useEffect(() => {
    setPreviewCurrentPage(1);
  }, [startDate, endDate, previewPageSize]);

  React.useEffect(() => {
    if (previewCurrentPage > previewPagesCount) {
      setPreviewCurrentPage(previewPagesCount);
    }
  }, [previewCurrentPage, previewPagesCount]);

  React.useEffect(() => {
    if (!currentGeneratingReport || (currentGeneratingReport.status !== 'queued' && currentGeneratingReport.status !== 'running')) {
      return;
    }
    const timer = window.setInterval(() => {
      setReportStatusNow(Date.now());
    }, 1000);
    return () => window.clearInterval(timer);
  }, [currentGeneratingReport]);

  const reportProgressMessage = (job: BillingReportJob) => {
    if (job.status_message) {
      return job.status_message;
    }
    if (job.status === 'queued') {
      return 'Queued. The background billing worker will start the workbook shortly.';
    }
    if (job.status === 'running') {
      return 'Running. Workbook generation is in progress in the background worker.';
    }
    return '';
  };

  const reportEtaMessage = (job: BillingReportJob) => {
    if (job.status === 'queued') {
      return 'Estimating start time...';
    }
    if (!job.estimated_completion_at || job.status !== 'running') {
      return 'ETA will appear once the workbook run is actively processing.';
    }
    const eta = new Date(job.estimated_completion_at).getTime() - reportStatusNow;
    if (eta <= 0) {
      return 'Finishing soon';
    }
    const totalSeconds = Math.round(eta / 1000);
    const minutes = Math.floor(totalSeconds / 60);
    const seconds = totalSeconds % 60;
    if (minutes <= 0) {
      return `Approx ${seconds}s remaining`;
    }
    return `Approx ${minutes}m ${seconds}s remaining`;
  };

  const reportProgressValue = (job: BillingReportJob) =>
    job.progress_pct || (job.status === 'completed' ? 100 : job.status === 'queued' ? 5 : 15);

  const reportElapsedMessage = (job: BillingReportJob) => {
    const baseTime = job.started_at || job.created_at;
    if (!baseTime) {
      return '';
    }
    const elapsedMs = Math.max(0, reportStatusNow - new Date(baseTime).getTime());
    const totalSeconds = Math.round(elapsedMs / 1000);
    const minutes = Math.floor(totalSeconds / 60);
    const seconds = totalSeconds % 60;
    if (minutes <= 0) {
      return `Elapsed ${seconds}s`;
    }
    return `Elapsed ${minutes}m ${seconds}s`;
  };

  const handleDownloadReport = async (report: BillingReportJob) => {
    try {
      setDownloadError(null);
      setDownloadingReportId(report.id);
      await apiClient.downloadBillingReport(report.id, `${report.name}.${report.format}`);
    } catch (error) {
      setDownloadError((error as Error).message || 'Failed to download billing report.');
    } finally {
      setDownloadingReportId(null);
    }
  };

  return (
    <AppLayout
      content={
        <div className="platform-page">
          <div className="platform-page__hero">
            <p className="platform-page__eyebrow">Billing Automation</p>
            <h1 className="platform-page__title">Generate production-ready AWS billing workbooks</h1>
            <p className="platform-page__description">
              Run daily account syncs, maintain bi-monthly consolidated billing history, and generate downloadable workbooks from the MSP payer view across all configured AWS accounts.
            </p>
            <div className="platform-hero-actions">
              <span className="platform-chip">Scope: all configured AWS accounts</span>
              <span className="platform-chip">Formats: XLSX, CSV, PDF, JSON</span>
              <span className="platform-chip">Cron-ready EC2 automation</span>
            </div>
          </div>
          <div className="platform-panel">
            <div className="platform-toolbar">
              <div className="platform-toolbar__copy">
                <h2 className="platform-toolbar__title">Billing Export Center</h2>
                <p className="platform-toolbar__subtitle">
                  Daily account-wise billing sync, bi-monthly consolidation, and workbook generation aligned to your retained billing history.
                </p>
              </div>
              <div className="platform-toolbar__actions">
                <Button
                  loading={runSync.isPending}
                  onClick={() => runSync.mutate({ run_date: endDate })}
                >
                  Run Daily Sync
                </Button>
                <Button
                  variant="primary"
                  loading={createReport.isPending}
                  onClick={() =>
                    createReport.mutate({
                      report_name: reportName,
                      output_format: outputFormat,
                      start_date: startDate,
                      end_date: endDate,
                    })
                  }
                >
                  Generate Report
                </Button>
                {latestCompletedReport && (
                  <Button
                    iconName="download"
                    loading={downloadingReportId === latestCompletedReport.id}
                    onClick={() => void handleDownloadReport(latestCompletedReport)}
                  >
                    Download latest
                  </Button>
                )}
              </div>
            </div>
          </div>

          <Alert type="info">
            Excel exports now generate a billing workbook with month-wise summary tabs such as `April 2026` and `May 2026`, plus account-name tabs like `OneTrac`, `HireOne`, or `Contact Center` for service-wise billing detail. Daily sync is Cost Explorer backed and designed for cron-based EC2 automation.
          </Alert>

          <Alert type="info">
            Billing automation always runs from the MSP consolidated payer view and generates workbook data for <strong>all configured AWS accounts</strong>. The left sidebar account still controls other pages, but it no longer limits billing export scope.
          </Alert>

          {(runSync.isSuccess || createReport.isSuccess || updateSchedules.isSuccess) && (
            <Alert type="success">
              {runSync.isSuccess && `Daily sync completed for ${runSync.data.run_date}. `}
              {createReport.isSuccess && `Billing report job ${createReport.data.name} queued. It will keep running in the background, and the app will notify you when it is ready to download even if you move to other pages. `}
              {updateSchedules.isSuccess && 'Schedule configuration saved.'}
            </Alert>
          )}

          {pageError && <Alert type="error">{pageError}</Alert>}

          {currentGeneratingReport && (currentGeneratingReport.status === 'queued' || currentGeneratingReport.status === 'running') && (
            <Alert type="info" header={`Generating report: ${currentGeneratingReport.name}`}>
              <SpaceBetween size="s">
                <Box>{reportProgressMessage(currentGeneratingReport)}</Box>
                <Box fontWeight="bold">{reportProgressValue(currentGeneratingReport)}% complete</Box>
                <ProgressBar
                  value={reportProgressValue(currentGeneratingReport)}
                  additionalInfo={reportEtaMessage(currentGeneratingReport)}
                  description={currentGeneratingReport.scope_mode === 'all_configured_accounts' ? 'Generating workbook for all configured AWS accounts' : 'Generating billing workbook'}
                  label={`Progress: ${reportProgressValue(currentGeneratingReport)}%`}
                />
                <ColumnLayout columns={2} variant="text-grid">
                  <Box>
                    <Box variant="awsui-key-label">Estimated time</Box>
                    <Box>{reportEtaMessage(currentGeneratingReport)}</Box>
                  </Box>
                  <Box>
                    <Box variant="awsui-key-label">Elapsed time</Box>
                    <Box>{reportElapsedMessage(currentGeneratingReport)}</Box>
                  </Box>
                </ColumnLayout>
              </SpaceBetween>
            </Alert>
          )}

          {previewError && (
            <Alert type="warning" header="Preview data is temporarily unavailable">
              {previewError}. Billing preview is optional for queueing a report, so you can still use `Generate Report` while the background workbook job runs.
            </Alert>
          )}

          {downloadError && <Alert type="error">{downloadError}</Alert>}

          {latestFailedReport?.error && (
            <Alert type="error" header={`Latest export failed: ${latestFailedReport.name}`}>
              {latestFailedReport.error}. Generate the report again after this fix is deployed. Failed jobs are not downloadable because the workbook was never created.
            </Alert>
          )}

          <Container header={<Header variant="h2">Report Controls</Header>}>
            <ColumnLayout columns={4} variant="text-grid">
              <FormField label="Start date">
                <Input value={startDate} placeholder="YYYY-MM-DD" onChange={({ detail }) => setStartDate(detail.value)} />
              </FormField>
              <FormField label="End date">
                <Input value={endDate} placeholder="YYYY-MM-DD" onChange={({ detail }) => setEndDate(detail.value)} />
              </FormField>
              <FormField label="Report name">
                <Input value={reportName} onChange={({ detail }) => setReportName(detail.value)} />
              </FormField>
              <FormField label="Output format">
                <Select
                  selectedOption={{ label: outputFormat.toUpperCase(), value: outputFormat }}
                  onChange={({ detail }) => setOutputFormat(detail.selectedOption.value || 'xlsx')}
                  options={[
                    { label: 'XLSX', value: 'xlsx' },
                    { label: 'CSV', value: 'csv' },
                    { label: 'PDF', value: 'pdf' },
                    { label: 'JSON', value: 'json' },
                  ]}
                />
              </FormField>
            </ColumnLayout>
          </Container>

          <ColumnLayout columns={3} variant="text-grid">
            <Container header={<Header variant="h3">Billing Snapshot</Header>}>
              <SpaceBetween size="s">
                <Box variant="awsui-key-label">Total cost</Box>
                <Box fontSize="heading-l">${previewSummary?.total_cost?.toFixed(2) || '0.00'}</Box>
                <Box variant="awsui-key-label">Accounts in scope</Box>
                <Box>{previewSummary?.account_count || 0}</Box>
                <Box variant="awsui-key-label">Services in scope</Box>
                <Box>{previewSummary?.service_count || 0}</Box>
                <Box variant="awsui-key-label">Daily records</Box>
                <Box>{previewSummary?.record_count || 0}</Box>
              </SpaceBetween>
            </Container>

            <Container header={<Header variant="h3">Top Accounts</Header>}>
              <SpaceBetween size="xs">
                {topAccounts.map((item) => (
                  <Box key={item.account_name}>
                    <Box variant="awsui-key-label">{item.account_name}</Box>
                    <Box>${item.total.toFixed(2)}</Box>
                  </Box>
                ))}
                {!topAccounts.length && <Box color="text-body-secondary">No billing rows in the selected window.</Box>}
              </SpaceBetween>
            </Container>

            <Container header={<Header variant="h3">Latest Sync</Header>}>
              {preview.data?.sync_runs?.[0] ? (
                <SpaceBetween size="xs">
                  <Box>
                    <StatusIndicator type="success">{preview.data.sync_runs[0].status}</StatusIndicator>
                  </Box>
                  <Box variant="awsui-key-label">Run date</Box>
                  <Box>{preview.data.sync_runs[0].run_date}</Box>
                  <Box variant="awsui-key-label">Inserted</Box>
                  <Box>{preview.data.sync_runs[0].inserted_records}</Box>
                  <Box variant="awsui-key-label">Updated</Box>
                  <Box>{preview.data.sync_runs[0].updated_records}</Box>
                </SpaceBetween>
              ) : (
                <Box color="text-body-secondary">No sync runs recorded yet.</Box>
              )}
            </Container>
          </ColumnLayout>

          <Container header={<Header variant="h2">Consolidated Monthly Billing Data</Header>}>
            <Table
              loading={preview.isLoading}
              items={preview.data?.consolidated_rows || []}
              columnDefinitions={[
                { id: 'month', header: 'Month', cell: (item: BillingConsolidatedRow) => item.month },
                { id: 'first_half_billing', header: '1 to 14 Billing', cell: (item: BillingConsolidatedRow) => `$${item.first_half_billing.toFixed(2)}` },
                { id: 'first_half_cutoff', header: '14th Date', cell: (item: BillingConsolidatedRow) => new Date(item.first_half_cutoff).toLocaleDateString() },
                { id: 'second_half_billing', header: '15 to Month End Billing', cell: (item: BillingConsolidatedRow) => `$${item.second_half_billing.toFixed(2)}` },
                { id: 'second_half_cutoff', header: 'Month End Date', cell: (item: BillingConsolidatedRow) => new Date(item.second_half_cutoff).toLocaleDateString() },
                { id: 'total', header: 'Total', cell: (item: BillingConsolidatedRow) => `$${item.total.toFixed(2)}` },
                { id: 'accounts_synced', header: 'Accounts Synced', cell: (item: BillingConsolidatedRow) => item.accounts_synced },
              ]}
              empty={<Box>No consolidated billing rows available for this period.</Box>}
            />
          </Container>

          <Container header={<Header variant="h2">Account Wise Billing Preview</Header>}>
            <Table
              loading={preview.isLoading}
              items={paginatedPreviewRows}
              columnDefinitions={[
                { id: 'date', header: 'Date', cell: (item: BillingAccountRow) => new Date(item.date).toLocaleDateString() },
                { id: 'account_name', header: 'Account Name', cell: (item: BillingAccountRow) => item.account_name },
                { id: 'account_id', header: 'Account Number', cell: (item: BillingAccountRow) => item.account_id },
                { id: 'aws_service', header: 'AWS Service', cell: (item: BillingAccountRow) => item.aws_service },
                { id: 'daily_cost', header: 'Daily Cost', cell: (item: BillingAccountRow) => `$${item.daily_cost.toFixed(2)}` },
                { id: 'month_total', header: 'Month Total', cell: (item: BillingAccountRow) => `$${item.month_total.toFixed(2)}` },
                { id: 'running_total', header: 'Running Total', cell: (item: BillingAccountRow) => `$${item.running_total.toFixed(2)}` },
                { id: 'notes', header: 'Notes', cell: (item: BillingAccountRow) => item.notes || '-' },
              ]}
              empty={<Box>No account-wise billing rows available for this period.</Box>}
              header={
                <Header
                  counter={`(${previewRows.length})`}
                  actions={
                    <div style={{ minWidth: 160 }}>
                      <Select
                        selectedOption={REPORT_PREVIEW_PAGE_SIZE_OPTIONS.find((option) => Number(option.value) === previewPageSize) || REPORT_PREVIEW_PAGE_SIZE_OPTIONS[0]}
                        options={REPORT_PREVIEW_PAGE_SIZE_OPTIONS}
                        onChange={({ detail }) => {
                          const nextValue = Number(detail.selectedOption.value || '20');
                          setPreviewPageSize(nextValue);
                        }}
                        ariaLabel="Rows per page"
                      />
                    </div>
                  }
                >
                  Daily billing rows
                </Header>
              }
              footer={
                previewRows.length > 0 ? (
                  <Pagination
                    currentPageIndex={normalizedPreviewCurrentPage}
                    pagesCount={previewPagesCount}
                    onChange={({ detail }) => setPreviewCurrentPage(detail.currentPageIndex)}
                    ariaLabels={{
                      nextPageLabel: 'Next page',
                      previousPageLabel: 'Previous page',
                      pageLabel: (pageNumber) => `Page ${pageNumber} of ${previewPagesCount}`,
                    }}
                  />
                ) : undefined
              }
            />
          </Container>

          <Container
            header={
              <Header
                variant="h2"
                actions={
                  <Button
                    loading={updateSchedules.isPending}
                    onClick={() =>
                      updateSchedules.mutate({
                        daily_sync_cron: buildDailyCron(dailySchedule),
                        midmonth_consolidation_cron: buildMidmonthCron(midSchedule),
                        month_end_consolidation_cron: buildMonthEndCron(monthEndSchedule),
                        report_generation_cron: buildReportCron(reportSchedule),
                      })
                    }
                  >
                    Save Schedules
                  </Button>
                }
              >
                EC2 Cron Schedule Configuration
              </Header>
            }
          >
            <SpaceBetween size="l">
              <Alert type="info">
                These schedules define when the platform should run billing sync, consolidation, and report generation jobs. You no longer need to understand cron syntax here. Just choose the time and recurrence you want, and the app saves the cron expression behind the scenes.
              </Alert>

              <ColumnLayout columns={2} variant="text-grid">
                <Container header={<Header variant="h3">{CRON_HELP.daily.label}</Header>}>
                  <SpaceBetween size="m">
                    <Box color="text-body-secondary">{CRON_HELP.daily.description}</Box>
                    <Box fontWeight="bold">Runs every day at {buildTimeLabel(dailySchedule.time)}.</Box>
                    <ColumnLayout columns={3} variant="text-grid">
                      <FormField label="Hour">
                        <Select
                          selectedOption={HOUR_12_OPTIONS.find((option) => option.value === getHour12Value(dailySchedule.time)) || null}
                          options={HOUR_12_OPTIONS}
                          onChange={({ detail }) => setDailySchedule((current) => updateEditorHour12(current, detail.selectedOption.value || '2'))}
                        />
                      </FormField>
                      <FormField label="AM / PM">
                        <Select
                          selectedOption={MERIDIEM_OPTIONS.find((option) => option.value === getMeridiemValue(dailySchedule.time)) || null}
                          options={MERIDIEM_OPTIONS}
                          onChange={({ detail }) => setDailySchedule((current) => updateEditorMeridiem(current, detail.selectedOption.value || 'AM'))}
                        />
                      </FormField>
                      <FormField label="Minute">
                        <Select
                          selectedOption={MINUTE_OPTIONS.find((option) => option.value === dailySchedule.time.minute) || null}
                          options={MINUTE_OPTIONS}
                          onChange={({ detail }) => setDailySchedule((current) => updateEditorTime(current, { minute: detail.selectedOption.value || '0' }))}
                        />
                      </FormField>
                    </ColumnLayout>
                    <Box color="text-body-secondary">Behind the scenes: <code>{buildDailyCron(dailySchedule)}</code></Box>
                  </SpaceBetween>
                </Container>

                <Container header={<Header variant="h3">{CRON_HELP.midmonth.label}</Header>}>
                  <SpaceBetween size="m">
                    <Box color="text-body-secondary">{CRON_HELP.midmonth.description}</Box>
                    <Box fontWeight="bold">Runs on the 14th of every month at {buildTimeLabel(midSchedule.time)}.</Box>
                    <ColumnLayout columns={3} variant="text-grid">
                      <FormField label="Hour">
                        <Select
                          selectedOption={HOUR_12_OPTIONS.find((option) => option.value === getHour12Value(midSchedule.time)) || null}
                          options={HOUR_12_OPTIONS}
                          onChange={({ detail }) => setMidSchedule((current) => updateEditorHour12(current, detail.selectedOption.value || '2'))}
                        />
                      </FormField>
                      <FormField label="AM / PM">
                        <Select
                          selectedOption={MERIDIEM_OPTIONS.find((option) => option.value === getMeridiemValue(midSchedule.time)) || null}
                          options={MERIDIEM_OPTIONS}
                          onChange={({ detail }) => setMidSchedule((current) => updateEditorMeridiem(current, detail.selectedOption.value || 'AM'))}
                        />
                      </FormField>
                      <FormField label="Minute">
                        <Select
                          selectedOption={MINUTE_OPTIONS.find((option) => option.value === midSchedule.time.minute) || null}
                          options={MINUTE_OPTIONS}
                          onChange={({ detail }) => setMidSchedule((current) => updateEditorTime(current, { minute: detail.selectedOption.value || '10' }))}
                        />
                      </FormField>
                    </ColumnLayout>
                    <Box color="text-body-secondary">Behind the scenes: <code>{buildMidmonthCron(midSchedule)}</code></Box>
                  </SpaceBetween>
                </Container>

                <Container header={<Header variant="h3">{CRON_HELP.monthEnd.label}</Header>}>
                  <SpaceBetween size="m">
                    <Box color="text-body-secondary">{CRON_HELP.monthEnd.description}</Box>
                    <Box fontWeight="bold">Runs near month-end at {buildTimeLabel(monthEndSchedule.time)}.</Box>
                    <ColumnLayout columns={3} variant="text-grid">
                      <FormField label="Hour">
                        <Select
                          selectedOption={HOUR_12_OPTIONS.find((option) => option.value === getHour12Value(monthEndSchedule.time)) || null}
                          options={HOUR_12_OPTIONS}
                          onChange={({ detail }) => setMonthEndSchedule((current) => updateEditorHour12(current, detail.selectedOption.value || '2'))}
                        />
                      </FormField>
                      <FormField label="AM / PM">
                        <Select
                          selectedOption={MERIDIEM_OPTIONS.find((option) => option.value === getMeridiemValue(monthEndSchedule.time)) || null}
                          options={MERIDIEM_OPTIONS}
                          onChange={({ detail }) => setMonthEndSchedule((current) => updateEditorMeridiem(current, detail.selectedOption.value || 'AM'))}
                        />
                      </FormField>
                      <FormField label="Minute">
                        <Select
                          selectedOption={MINUTE_OPTIONS.find((option) => option.value === monthEndSchedule.time.minute) || null}
                          options={MINUTE_OPTIONS}
                          onChange={({ detail }) => setMonthEndSchedule((current) => updateEditorTime(current, { minute: detail.selectedOption.value || '20' }))}
                        />
                      </FormField>
                    </ColumnLayout>
                    <Box color="text-body-secondary">Behind the scenes: <code>{buildMonthEndCron(monthEndSchedule)}</code></Box>
                  </SpaceBetween>
                </Container>

                <Container header={<Header variant="h3">{CRON_HELP.report.label}</Header>}>
                  <SpaceBetween size="m">
                    <Box color="text-body-secondary">{CRON_HELP.report.description}</Box>
                    <Box fontWeight="bold">
                      Runs every {WEEKDAY_OPTIONS.find((option) => option.value === (reportSchedule.weekday || '1'))?.label || 'Monday'} at {buildTimeLabel(reportSchedule.time)}.
                    </Box>
                    <ColumnLayout columns={4} variant="text-grid">
                      <FormField label="Day">
                        <Select
                          selectedOption={WEEKDAY_OPTIONS.find((option) => option.value === (reportSchedule.weekday || '1')) || null}
                          options={WEEKDAY_OPTIONS}
                          onChange={({ detail }) =>
                            setReportSchedule((current) => ({
                              ...current,
                              weekday: detail.selectedOption.value || '1',
                              custom: false,
                            }))
                          }
                        />
                      </FormField>
                      <FormField label="Hour">
                        <Select
                          selectedOption={HOUR_12_OPTIONS.find((option) => option.value === getHour12Value(reportSchedule.time)) || null}
                          options={HOUR_12_OPTIONS}
                          onChange={({ detail }) => setReportSchedule((current) => updateEditorHour12(current, detail.selectedOption.value || '2'))}
                        />
                      </FormField>
                      <FormField label="AM / PM">
                        <Select
                          selectedOption={MERIDIEM_OPTIONS.find((option) => option.value === getMeridiemValue(reportSchedule.time)) || null}
                          options={MERIDIEM_OPTIONS}
                          onChange={({ detail }) => setReportSchedule((current) => updateEditorMeridiem(current, detail.selectedOption.value || 'AM'))}
                        />
                      </FormField>
                      <FormField label="Minute">
                        <Select
                          selectedOption={MINUTE_OPTIONS.find((option) => option.value === reportSchedule.time.minute) || null}
                          options={MINUTE_OPTIONS}
                          onChange={({ detail }) => setReportSchedule((current) => updateEditorTime(current, { minute: detail.selectedOption.value || '30' }))}
                        />
                      </FormField>
                    </ColumnLayout>
                    <Box color="text-body-secondary">Behind the scenes: <code>{buildReportCron(reportSchedule)}</code></Box>
                  </SpaceBetween>
                </Container>
              </ColumnLayout>

              <Alert type="warning">
                Saving these values updates the billing automation schedule configuration in the app. Automatic execution still depends on your deployed scheduler or EC2 cron setup.
              </Alert>
            </SpaceBetween>
          </Container>

          <Container header={<Header variant="h2">Billing Report History</Header>}>
            <Table
              loading={history.isLoading}
              items={billingHistory}
              columnDefinitions={[
                { id: 'name', header: 'Report', cell: (item: BillingReportJob) => item.name },
                { id: 'format', header: 'Format', cell: (item: BillingReportJob) => item.format.toUpperCase() },
                { id: 'status', header: 'Status', cell: (item: BillingReportJob) => <Badge color={historyStatus(item.status)}>{item.status}</Badge> },
                { id: 'created_at', header: 'Created', cell: (item: BillingReportJob) => new Date(item.created_at).toLocaleString() },
                {
                  id: 'progress',
                  header: 'Progress',
                  cell: (item: BillingReportJob) =>
                    item.status === 'queued' ? (
                      <SpaceBetween size="xs">
                        <Box fontWeight="bold">{reportProgressValue(item)}% complete</Box>
                        <ProgressBar
                          value={reportProgressValue(item)}
                          description={item.status_message || 'Waiting for background worker'}
                          additionalInfo="Queued"
                        />
                      </SpaceBetween>
                    ) : item.status === 'running' ? (
                      <SpaceBetween size="xs">
                        <Box fontWeight="bold">{reportProgressValue(item)}% complete</Box>
                        <ProgressBar
                          value={reportProgressValue(item)}
                          description={item.status_message || 'Workbook generation in progress'}
                          additionalInfo={reportEtaMessage(item) || 'Running in background'}
                        />
                      </SpaceBetween>
                    ) : item.status === 'failed' ? (
                      <Box color="text-status-error">{item.error || 'Report generation failed.'}</Box>
                    ) : (
                      <SpaceBetween size="xs">
                        <Box fontWeight="bold">100% complete</Box>
                        <ProgressBar
                          value={100}
                          status="success"
                          description="Workbook ready"
                          additionalInfo="Completed"
                        />
                      </SpaceBetween>
                    ),
                },
                { id: 'size_bytes', header: 'Size', cell: (item: BillingReportJob) => (item.size_bytes ? `${Math.round(item.size_bytes / 1024)} KB` : '-') },
                {
                  id: 'details',
                  header: 'Details',
                  cell: (item: BillingReportJob) =>
                    item.status === 'completed' ? (
                      <Box color="text-body-secondary">
                        {item.completed_at ? `Completed ${new Date(item.completed_at).toLocaleString()}` : 'Workbook ready'}
                      </Box>
                    ) : item.status === 'running' ? (
                      <Box color="text-body-secondary">
                        {item.started_at ? `Started ${new Date(item.started_at).toLocaleString()}` : 'Running in background'}
                      </Box>
                    ) : item.status === 'queued' ? (
                      <Box color="text-body-secondary">
                        {item.updated_at ? `Queued ${new Date(item.updated_at).toLocaleString()}` : 'Queued for worker pickup'}
                      </Box>
                    ) : item.status === 'failed' ? (
                      <Box color="text-status-error">
                        {item.completed_at ? `Failed ${new Date(item.completed_at).toLocaleString()}` : 'Report generation failed'}
                      </Box>
                    ) : (
                      <Box color="text-body-secondary">Status unavailable</Box>
                    ),
                },
                {
                  id: 'actions',
                  header: 'Actions',
                  cell: (item: BillingReportJob) =>
                    item.status === 'completed' ? (
                      <Button
                        variant="inline-link"
                        loading={downloadingReportId === item.id}
                        onClick={() => void handleDownloadReport(item)}
                      >
                        Download
                      </Button>
                    ) : (
                      <Box color="text-body-secondary">Download unavailable</Box>
                    ),
                },
              ]}
              empty={<Box>No billing export jobs yet.</Box>}
            />
          </Container>
        </div>
      }
      navigation={<NavigationPanel />}
      navigationOpen={true}
      toolsHide={true}
    />
  );
}

export default ReportsPage;
