import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { apiClient } from '../services/api/apiClient';
import { useAccountStore } from '../store/accountStore';
import type {
  AnomalyResponse,
  ComparisonResponse,
  CostAnalyticsResponse,
  CostFilterOptions,
  CostFilterState,
  DrilldownResponse,
  ForecastResponse,
} from '../types/cost';

function toLocalIsoDate(value: Date): string {
  const year = value.getFullYear();
  const month = String(value.getMonth() + 1).padStart(2, '0');
  const day = String(value.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
}

function normalizeDateRange<T extends { startDate?: string; endDate?: string }>(filters: T): T {
  const startDate = filters.startDate?.trim();
  const endDate = filters.endDate?.trim();
  if (!startDate || !endDate || startDate <= endDate) {
    return filters;
  }
  return {
    ...filters,
    startDate: endDate,
    endDate: startDate,
  };
}

const today = new Date();
const defaultStart = new Date(today);
defaultStart.setDate(today.getDate() - 90);

export const defaultCostFilters: CostFilterState = {
  startDate: toLocalIsoDate(defaultStart),
  endDate: toLocalIsoDate(today),
  accounts: [],
  regions: [],
  services: [],
  usageTypes: [],
  recordTypes: [],
  project: [],
  environment: [],
  ownership: [],
  type: [],
  team: [],
  costCenter: [],
  severity: undefined,
};

export function useSavedCostFilters() {
  const selectedAccountId = useAccountStore((state) => state.selectedAccount?.id || 'default');
  const storageKey = `cost-intelligence-filters:${selectedAccountId}`;

  const readStoredFilters = (): CostFilterState => {
    const raw = window.localStorage.getItem(storageKey);
    if (!raw) return defaultCostFilters;
    try {
      return normalizeDateRange({ ...defaultCostFilters, ...JSON.parse(raw) });
    } catch {
      return defaultCostFilters;
    }
  };

  const [filters, setFilters] = useState<CostFilterState>(readStoredFilters);

  useEffect(() => {
    setFilters(readStoredFilters());
  }, [storageKey]);

  const updateFilters = (next: CostFilterState) => {
    const normalized = normalizeDateRange(next);
    setFilters(normalized);
    window.localStorage.setItem(storageKey, JSON.stringify(normalized));
  };

  return { filters, updateFilters };
}

export function useCostAnalytics(
  filters: CostFilterState,
  comparisonBy = 'service',
  drilldownPath: string[] = ['service', 'account', 'region'],
  activeTabId = 'overview',
) {
  const selectedAccountId = useAccountStore((state) => state.selectedAccount?.id || 'default');
  const normalizedFilters = normalizeDateRange(filters);
  const COST_CACHE_WINDOW_MS = 12 * 60 * 60_000;
  const stableRealtimeOptions = {
    retry: false,
    refetchOnWindowFocus: false as const,
    refetchOnReconnect: false as const,
    staleTime: COST_CACHE_WINDOW_MS,
    gcTime: 2 * COST_CACHE_WINDOW_MS,
  };

  const wantsCoreForecast = activeTabId === 'overview' || activeTabId === 'forecast';
  const wantsExtendedForecast = activeTabId === 'forecast';
  const wantsAnomalies = activeTabId === 'anomalies';
  const wantsDrilldown = activeTabId === 'drilldown';

  const analytics = useQuery<CostAnalyticsResponse>({
    queryKey: ['cost-analytics', selectedAccountId, normalizedFilters],
    queryFn: () => apiClient.getCostAnalytics(normalizedFilters),
    ...stableRealtimeOptions,
  });

  const coreAnalyticsReady = Boolean(analytics.data);
  const analyticsSettled = coreAnalyticsReady || Boolean(analytics.error);

  const filterOptions = useQuery<CostFilterOptions>({
    queryKey: ['cost-filter-options', selectedAccountId, normalizedFilters.startDate, normalizedFilters.endDate],
    queryFn: () => apiClient.getCostFilterOptions(normalizedFilters.startDate, normalizedFilters.endDate),
    enabled: analyticsSettled,
    ...stableRealtimeOptions,
  });

  const forecast7 = useQuery<ForecastResponse>({
    queryKey: ['cost-forecast', selectedAccountId, normalizedFilters, 7],
    queryFn: () => apiClient.getCostForecast(normalizedFilters, 7),
    enabled: wantsCoreForecast && coreAnalyticsReady,
    ...stableRealtimeOptions,
  });

  const forecast30 = useQuery<ForecastResponse>({
    queryKey: ['cost-forecast', selectedAccountId, normalizedFilters, 30],
    queryFn: () => apiClient.getCostForecast(normalizedFilters, 30),
    enabled: wantsCoreForecast && coreAnalyticsReady,
    ...stableRealtimeOptions,
  });

  const forecast90 = useQuery<ForecastResponse>({
    queryKey: ['cost-forecast', selectedAccountId, normalizedFilters, 90],
    queryFn: () => apiClient.getCostForecast(normalizedFilters, 90),
    enabled: wantsExtendedForecast && coreAnalyticsReady,
    ...stableRealtimeOptions,
  });

  const serviceForecast = useQuery<ForecastResponse>({
    queryKey: ['cost-forecast-service', selectedAccountId, normalizedFilters, 30],
    queryFn: () => apiClient.getCostForecast(normalizedFilters, 30, 'service'),
    enabled: wantsExtendedForecast && coreAnalyticsReady,
    ...stableRealtimeOptions,
  });

  const anomalies = useQuery<AnomalyResponse>({
    queryKey: ['cost-anomalies', selectedAccountId, normalizedFilters],
    queryFn: () => apiClient.getCostAnomalies(normalizedFilters),
    enabled: wantsAnomalies && coreAnalyticsReady,
    ...stableRealtimeOptions,
  });

  const comparison = useQuery<ComparisonResponse>({
    queryKey: ['cost-comparison', selectedAccountId, normalizedFilters, comparisonBy],
    queryFn: () => apiClient.getCostComparison(normalizedFilters, comparisonBy),
    enabled: wantsDrilldown && coreAnalyticsReady,
    ...stableRealtimeOptions,
  });

  const drilldown = useQuery<DrilldownResponse>({
    queryKey: ['cost-drilldown', selectedAccountId, normalizedFilters, drilldownPath.join('-')],
    queryFn: () => apiClient.getCostDrilldown(normalizedFilters, drilldownPath),
    enabled: wantsDrilldown && coreAnalyticsReady,
    ...stableRealtimeOptions,
  });

  const loading = analytics.isLoading || (!coreAnalyticsReady && filterOptions.isLoading);

  const error = analytics.error || (!coreAnalyticsReady ? filterOptions.error : null);

  return {
    loading,
    error,
    analytics: analytics.data,
    filterOptions: filterOptions.data,
    forecast7: forecast7.data,
    forecast30: forecast30.data,
    forecast90: forecast90.data,
    serviceForecast: serviceForecast.data,
    anomalies: anomalies.data,
    comparison: comparison.data,
    drilldown: drilldown.data,
    analyticsState: analytics,
    filterOptionsState: filterOptions,
    forecast7State: forecast7,
    forecast30State: forecast30,
    forecast90State: forecast90,
    serviceForecastState: serviceForecast,
    anomaliesState: anomalies,
    comparisonState: comparison,
    drilldownState: drilldown,
  };
}

export function useReports(enabled = true) {
  const selectedAccountId = useAccountStore((state) => state.selectedAccount?.id || 'default');
  const history = useQuery({
    queryKey: ['report-history', selectedAccountId],
    queryFn: () => apiClient.getReportHistory(),
    enabled,
    retry: false,
    refetchOnWindowFocus: false,
    staleTime: 30_000,
    refetchInterval: query => {
      if (query.state.error) return false;
      const jobs = query.state.data || [];
      return jobs.some((job: { status?: string }) => job.status === 'queued' || job.status === 'running') ? 10_000 : false;
    },
  });

  const createReport = useMutation({
    mutationFn: apiClient.generateReport.bind(apiClient),
  });

  return { history, createReport };
}

export function useBillingAutomation(startDate?: string, endDate?: string) {
  const queryClient = useQueryClient();
  const selectedAccountId = useAccountStore((state) => state.selectedAccount?.id || 'default');
  const normalizedRange = normalizeDateRange({ startDate, endDate });
  const preview = useQuery({
    queryKey: ['billing-preview', selectedAccountId, normalizedRange.startDate, normalizedRange.endDate],
    queryFn: () => apiClient.getBillingPreview({ start_date: normalizedRange.startDate, end_date: normalizedRange.endDate, sync_missing: false }),
    enabled: Boolean(normalizedRange.startDate && normalizedRange.endDate),
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });

  const history = useQuery({
    queryKey: ['billing-report-history', selectedAccountId],
    queryFn: () => apiClient.getBillingReportHistory(),
    retry: false,
    refetchOnWindowFocus: false,
    refetchInterval: query => {
      if (query.state.error) return false;
      const jobs = query.state.data || [];
      return jobs.some((job: { status?: string }) => job.status === 'queued' || job.status === 'running') ? 3_000 : false;
    },
  });

  const schedules = useQuery({
    queryKey: ['billing-schedules', selectedAccountId],
    queryFn: () => apiClient.getBillingSchedules(),
    retry: false,
    refetchOnWindowFocus: false,
  });

  const runSync = useMutation({
    mutationFn: apiClient.runDailyBillingSync.bind(apiClient),
  });

  const createReport = useMutation({
    mutationFn: apiClient.generateBillingReport.bind(apiClient),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ['billing-report-history', selectedAccountId] });
    },
  });

  const updateSchedules = useMutation({
    mutationFn: apiClient.updateBillingSchedules.bind(apiClient),
  });

  return { preview, history, schedules, runSync, createReport, updateSchedules };
}
