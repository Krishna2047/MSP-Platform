import React, { useEffect, useMemo, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Select, { SelectProps } from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { useAccountStore } from '../store/accountStore';
import { apiClient } from '../services/api/apiClient';
import { AddAccountModal } from './AddAccountModal';
import { DeleteAccountModal } from './DeleteAccountModal';
import { EditAccountModal } from './EditAccountModal';
import type { Account } from '../types';

const ACCOUNT_CACHE_KEY = 'msp-account-list-cache';
const ACCOUNT_CACHE_TS_KEY = 'msp-account-list-cache-ts';
const ACCOUNT_CACHE_TTL_MS = 5 * 60 * 1000;

function readCachedAccounts(): Account[] {
  if (typeof window === 'undefined') {
    return [];
  }
  try {
    const raw = window.sessionStorage.getItem(ACCOUNT_CACHE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function readCachedAccountsTimestamp(): number {
  if (typeof window === 'undefined') {
    return 0;
  }
  const raw = window.sessionStorage.getItem(ACCOUNT_CACHE_TS_KEY);
  const parsed = raw ? Number(raw) : 0;
  return Number.isFinite(parsed) ? parsed : 0;
}

function getStatusLabel(status: string) {
  switch (status) {
    case 'active':
      return 'Active';
    case 'expired':
      return 'Expired';
    case 'error':
      return 'Error';
    default:
      return 'Unknown';
  }
}

export function AccountContextBar({ variant = 'hero' }: { variant?: 'hero' | 'sidebar' }) {
  const { accounts: storedAccounts, selectedAccount, setSelectedAccount, setAccounts } = useAccountStore();
  const [isLoading, setIsLoading] = useState(false);
  const [refreshError, setRefreshError] = useState('');
  const [showAddAccountModal, setShowAddAccountModal] = useState(false);
  const [showDeleteAccountModal, setShowDeleteAccountModal] = useState(false);
  const [showEditAccountModal, setShowEditAccountModal] = useState(false);

  const fetchAccounts = async () => {
    setIsLoading(true);
    try {
      const accountList = await apiClient.getAccounts();
      setAccounts(accountList);
      if (typeof window !== 'undefined') {
        window.sessionStorage.setItem(ACCOUNT_CACHE_KEY, JSON.stringify(accountList));
        window.sessionStorage.setItem(ACCOUNT_CACHE_TS_KEY, String(Date.now()));
      }

      if (!selectedAccount && accountList.length > 0) {
        const defaultAccount = accountList.find((acc) => acc.id === 'default') || accountList[0];
        setSelectedAccount(defaultAccount);
      } else if (selectedAccount) {
        const refreshedSelection = accountList.find((acc) => acc.id === selectedAccount.id);
        if (refreshedSelection) {
          setSelectedAccount(refreshedSelection);
        }
      }
    } catch (error) {
      console.error('Failed to fetch accounts:', error);
      const fallbackAccounts: Account[] = [
        {
          id: 'default',
          name: 'Customer-POC',
          type: 'msp',
          status: 'active',
        },
      ];
      setAccounts(fallbackAccounts);
      if (!selectedAccount) {
        setSelectedAccount(fallbackAccounts[0]);
      }
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    const cachedAccounts = readCachedAccounts();
    const cacheAgeMs = Date.now() - readCachedAccountsTimestamp();
    const shouldRefreshImmediately = cacheAgeMs <= 0 || cacheAgeMs > ACCOUNT_CACHE_TTL_MS;

    if (cachedAccounts.length && (!storedAccounts || storedAccounts.length === 0)) {
      setAccounts(cachedAccounts);
      if (!selectedAccount) {
        const defaultAccount = cachedAccounts.find((acc) => acc.id === 'default') || cachedAccounts[0];
        setSelectedAccount(defaultAccount);
      }
    }

    if (shouldRefreshImmediately || !cachedAccounts.length) {
      fetchAccounts();
      return;
    }

    const timer = window.setTimeout(() => {
      fetchAccounts();
    }, 1200);

    return () => window.clearTimeout(timer);
  }, []);

  const customerAccounts = useMemo(
    () => (storedAccounts ?? []).filter((account) => account.type === 'customer'),
    [storedAccounts],
  );

  const accountOptions: SelectProps.Options = useMemo(
    () =>
      (storedAccounts ?? []).map((account) => ({
        label:
          account.type === 'customer'
            ? `${getStatusLabel(account.status)} ${account.name} (${account.account_id})`
            : account.name,
        value: account.id,
        description: account.type === 'customer' ? account.role_name || 'Customer account' : 'Current MSP workspace',
        iconName: account.type === 'msp' ? 'settings' : 'user-profile',
      })),
    [storedAccounts],
  );

  const currentOption = accountOptions.find((option) => option.value === selectedAccount?.id) || accountOptions[0] || null;

  const handleAccountChange = async (option: SelectProps.Option | null) => {
    if (!option) return;
    const account = (storedAccounts ?? []).find((acc) => acc.id === option.value);
    if (account) {
      setSelectedAccount(account);
    }
    try {
      await apiClient.switchAccount(option.value!);
    } catch (error) {
      console.warn('Account switch warmup failed:', error);
    }
  };

  const handleRefreshAccounts = async () => {
    setIsLoading(true);
    setRefreshError('');
    try {
      const refreshResult = await apiClient.refreshAllAccounts();
      if (refreshResult.success && refreshResult.failed > 0 && refreshResult.results) {
        const failedAccounts = refreshResult.results.filter((item: any) => item.status === 'failed' || item.status === 'error');
        if (failedAccounts.length > 0) {
          const details = failedAccounts.map((item: any) => `- ${item.account}: ${item.error || item.message}`).join('\n');
          setRefreshError(`Refresh completed with failures:\n${details}`);
        }
      }
      await fetchAccounts();
    } catch (error) {
      console.error('Account refresh failed:', error);
      setRefreshError(error instanceof Error ? error.message : 'Account refresh failed.');
      await fetchAccounts();
    } finally {
      setIsLoading(false);
    }
  };

  if (variant === 'sidebar') {
    return (
      <>
        <div className="platform-nav-account">
          <p className="platform-nav__section-label">Account Context</p>
          <SpaceBetween size="m">
            <div>
              <Box fontSize="heading-s" fontWeight="bold">
                {selectedAccount?.name || 'Customer-POC'}
              </Box>
              <Box color="text-body-secondary" fontSize="body-s">
                {selectedAccount?.type === 'customer'
                  ? `${getStatusLabel(selectedAccount.status)} customer workspace`
                  : 'Primary MSP workspace'}
              </Box>
            </div>

            <div className="platform-account-select platform-account-select--sidebar">
              <Select
                selectedOption={currentOption}
                options={accountOptions}
                onChange={({ detail }) => handleAccountChange(detail.selectedOption)}
                placeholder={isLoading ? 'Loading accounts...' : 'Select AWS account'}
                expandToViewport
              />
            </div>

            <div className="platform-inline-actions platform-inline-actions--stacked">
              <Button iconName="add-plus" variant="normal" onClick={() => setShowAddAccountModal(true)}>
                Add
              </Button>
              <Button
                iconName="edit"
                variant="normal"
                onClick={() => setShowEditAccountModal(true)}
                disabled={selectedAccount?.type !== 'customer'}
              >
                Edit
              </Button>
              <Button
                iconName="remove"
                variant="normal"
                onClick={() => setShowDeleteAccountModal(true)}
                disabled={customerAccounts.length === 0}
              >
                Delete
              </Button>
              <Button iconName="refresh" variant="primary" onClick={handleRefreshAccounts} loading={isLoading}>
                Refresh
              </Button>
            </div>

            <div className="platform-account-bar__meta platform-account-bar__meta--sidebar">
              <span className="platform-chip">{storedAccounts.length || 1} accounts</span>
              <span className="platform-chip">{customerAccounts.length} customers</span>
            </div>
          </SpaceBetween>
        </div>

        {refreshError ? (
          <Alert type="warning" dismissible onDismiss={() => setRefreshError('')}>
            {refreshError}
          </Alert>
        ) : null}

        <AddAccountModal
          visible={showAddAccountModal}
          onDismiss={() => setShowAddAccountModal(false)}
          onAccountAdded={fetchAccounts}
        />
        <DeleteAccountModal
          visible={showDeleteAccountModal}
          accounts={storedAccounts}
          onDismiss={() => setShowDeleteAccountModal(false)}
          onAccountDeleted={fetchAccounts}
        />
        <EditAccountModal
          visible={showEditAccountModal}
          account={selectedAccount?.type === 'customer' ? selectedAccount : null}
          onDismiss={() => setShowEditAccountModal(false)}
          onAccountUpdated={fetchAccounts}
        />
      </>
    );
  }

  return (
    <>
      <div className="platform-account-bar">
        <div className="platform-account-bar__copy">
          <p className="platform-nav__section-label">Account Context</p>
          <h2 className="platform-account-bar__title">
            {selectedAccount?.name || 'Customer-POC'}
            {selectedAccount?.account_id ? ` (${selectedAccount.account_id})` : ''}
          </h2>
          <p className="platform-account-bar__subtitle">
            Switch the live AWS account context here. All page queries, reports, alerts, chat, and analysis use the selected workspace target.
          </p>
          <div className="platform-account-bar__meta">
            <span className="platform-chip">{storedAccounts.length || 1} accounts available</span>
            <span className="platform-chip">{customerAccounts.length} customer accounts onboarded</span>
            <span className="platform-chip">
              {selectedAccount?.type === 'customer' ? `Status: ${selectedAccount.status}` : 'MSP primary workspace'}
            </span>
          </div>
        </div>

        <div className="platform-account-bar__controls">
          <div className="platform-account-select">
            <Select
              selectedOption={currentOption}
              options={accountOptions}
              onChange={({ detail }) => handleAccountChange(detail.selectedOption)}
              placeholder={isLoading ? 'Loading accounts...' : 'Select AWS account'}
              expandToViewport
            />
          </div>
          <div className="platform-inline-actions">
            <Button iconName="add-plus" variant="normal" onClick={() => setShowAddAccountModal(true)}>
              Add
            </Button>
            <Button
              iconName="edit"
              variant="normal"
              onClick={() => setShowEditAccountModal(true)}
              disabled={selectedAccount?.type !== 'customer'}
            >
              Edit
            </Button>
            <Button
              iconName="remove"
              variant="normal"
              onClick={() => setShowDeleteAccountModal(true)}
              disabled={customerAccounts.length === 0}
            >
              Delete
            </Button>
            <Button iconName="refresh" variant="primary" onClick={handleRefreshAccounts} loading={isLoading}>
              Refresh
            </Button>
          </div>
        </div>
      </div>

      {refreshError ? (
        <Alert type="warning" dismissible onDismiss={() => setRefreshError('')}>
          {refreshError}
        </Alert>
      ) : null}

      <AddAccountModal
        visible={showAddAccountModal}
        onDismiss={() => setShowAddAccountModal(false)}
        onAccountAdded={fetchAccounts}
      />
      <DeleteAccountModal
        visible={showDeleteAccountModal}
        accounts={storedAccounts}
        onDismiss={() => setShowDeleteAccountModal(false)}
        onAccountDeleted={fetchAccounts}
      />
      <EditAccountModal
        visible={showEditAccountModal}
        account={selectedAccount?.type === 'customer' ? selectedAccount : null}
        onDismiss={() => setShowEditAccountModal(false)}
        onAccountUpdated={fetchAccounts}
      />
    </>
  );
}
