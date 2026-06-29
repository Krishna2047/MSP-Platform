import React, { useEffect, useMemo, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { useLocation, useNavigate } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { apiClient } from '../services/api/apiClient';
import type { BillingReportJob } from '../types/platform';
import { useAuth } from '../hooks/useAuth';

type NoticeItem = {
  id: string;
  type: 'success' | 'error' | 'info';
  header: string;
  content: string;
  reportId?: string;
};

const TRACKED_JOBS_KEY = 'billing-report-tracked-jobs';
const NOTIFIED_JOBS_KEY = 'billing-report-notified-jobs';

function readStringSet(storageKey: string): Set<string> {
  if (typeof window === 'undefined') {
    return new Set<string>();
  }
  try {
    const raw = window.sessionStorage.getItem(storageKey);
    if (!raw) {
      return new Set<string>();
    }
    const values = JSON.parse(raw);
    return Array.isArray(values) ? new Set(values.filter((value): value is string => typeof value === 'string')) : new Set<string>();
  } catch {
    return new Set<string>();
  }
}

function writeStringSet(storageKey: string, values: Set<string>) {
  if (typeof window === 'undefined') {
    return;
  }
  window.sessionStorage.setItem(storageKey, JSON.stringify(Array.from(values)));
}

function buildTerminalSignature(job: BillingReportJob) {
  return `${job.id}:${job.status}:${job.completed_at || job.updated_at || job.created_at}`;
}

function maybeSendBrowserNotification(title: string, body: string) {
  if (typeof window === 'undefined' || !('Notification' in window)) {
    return;
  }
  if (window.Notification.permission === 'granted') {
    new window.Notification(title, { body });
  }
}

export function BillingReportNotifier() {
  const navigate = useNavigate();
  const location = useLocation();
  const { isAuthenticated, loading } = useAuth();
  const [items, setItems] = useState<NoticeItem[]>([]);
  const [trackedJobs, setTrackedJobs] = useState<Set<string>>(() => readStringSet(TRACKED_JOBS_KEY));
  const [notifiedJobs, setNotifiedJobs] = useState<Set<string>>(() => readStringSet(NOTIFIED_JOBS_KEY));
  const shouldPollHistory = isAuthenticated && !loading && (location.pathname.startsWith('/reports') || trackedJobs.size > 0);

  const history = useQuery({
    queryKey: ['global-billing-report-history'],
    queryFn: () => apiClient.getBillingReportHistory(),
    enabled: shouldPollHistory,
    retry: false,
    refetchOnWindowFocus: false,
    staleTime: 10_000,
    refetchInterval: (query) => {
      if (query.state.error) {
        return 30_000;
      }
      const jobs = query.state.data || [];
      return jobs.some((job: BillingReportJob) => job.status === 'queued' || job.status === 'running') ? 10_000 : 30_000;
    },
  });

  useEffect(() => {
    if (!isAuthenticated) {
      setItems([]);
    }
  }, [isAuthenticated]);

  useEffect(() => {
    writeStringSet(TRACKED_JOBS_KEY, trackedJobs);
  }, [trackedJobs]);

  useEffect(() => {
    writeStringSet(NOTIFIED_JOBS_KEY, notifiedJobs);
  }, [notifiedJobs]);

  useEffect(() => {
    const handleQueued = (event: Event) => {
      const detail = (event as CustomEvent<BillingReportJob>).detail;
      if (!detail?.id) {
        return;
      }
      setTrackedJobs((current) => {
        const next = new Set(current);
        next.add(detail.id);
        return next;
      });
    };

    window.addEventListener('billing-report-job-queued', handleQueued as EventListener);
    return () => window.removeEventListener('billing-report-job-queued', handleQueued as EventListener);
  }, []);

  useEffect(() => {
    const jobs = history.data || [];
    if (!jobs.length) {
      return;
    }

    const activeJobIds = jobs
      .filter((job) => job.status === 'queued' || job.status === 'running')
      .map((job) => job.id);

    if (activeJobIds.length) {
      setTrackedJobs((current) => {
        const next = new Set(current);
        activeJobIds.forEach((jobId) => next.add(jobId));
        return next;
      });
    }

    const trackedJobIds = Array.from(trackedJobs);
    if (!trackedJobIds.length) {
      return;
    }

    const jobsById = new Map(jobs.map((job) => [job.id, job]));
    const completedNotices: NoticeItem[] = [];
    const nextTracked = new Set(trackedJobs);
    const nextNotified = new Set(notifiedJobs);

    trackedJobIds.forEach((jobId) => {
      const job = jobsById.get(jobId);
      if (!job) {
        return;
      }
      if (job.status !== 'completed' && job.status !== 'failed') {
        return;
      }

      const signature = buildTerminalSignature(job);
      if (nextNotified.has(signature)) {
        nextTracked.delete(jobId);
        return;
      }

      if (job.status === 'completed') {
        completedNotices.push({
          id: signature,
          type: 'success',
          header: 'Billing report ready to download',
          content: `${job.name} finished in the background and is ready from Billing Report History.`,
          reportId: job.id,
        });
        maybeSendBrowserNotification('Billing report ready', `${job.name} is ready to download.`);
      } else {
        completedNotices.push({
          id: signature,
          type: 'error',
          header: 'Billing report generation failed',
          content: job.error || `${job.name} failed in the background worker. Open Reports to review the error and retry.`,
          reportId: job.id,
        });
        maybeSendBrowserNotification('Billing report failed', job.error || `${job.name} failed to generate.`);
      }

      nextTracked.delete(jobId);
      nextNotified.add(signature);
    });

    if (completedNotices.length) {
      setItems((current) => [...completedNotices, ...current].slice(0, 3));
      setTrackedJobs(nextTracked);
      setNotifiedJobs(nextNotified);
    }
  }, [history.data, notifiedJobs, trackedJobs]);

  const visibleItems = useMemo(() => items.slice(0, 3), [items]);

  if (loading || !isAuthenticated || !visibleItems.length) {
    return null;
  }

  return (
    <div
      style={{
        position: 'fixed',
        top: 18,
        right: 18,
        zIndex: 2000,
        width: 'min(520px, calc(100vw - 36px))',
      }}
    >
      <SpaceBetween size="s">
        {visibleItems.map((item) => (
          <Alert
            key={item.id}
            type={item.type}
            header={item.header}
            dismissible
            onDismiss={() => setItems((current) => current.filter((entry) => entry.id !== item.id))}
            action={
              <SpaceBetween direction="horizontal" size="xs">
                <Button
                  variant="link"
                  onClick={() => navigate('/reports')}
                >
                  Open reports
                </Button>
              </SpaceBetween>
            }
          >
            <Box>{item.content}</Box>
          </Alert>
        ))}
      </SpaceBetween>
    </div>
  );
}
