import React, { useEffect, useState } from 'react';
import Modal from '@cloudscape-design/components/modal';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import FormField from '@cloudscape-design/components/form-field';
import Input from '@cloudscape-design/components/input';
import Alert from '@cloudscape-design/components/alert';
import type { Account } from '../types';
import { apiClient } from '../services/api/apiClient';

interface EditAccountModalProps {
  visible: boolean;
  account: Account | null;
  onDismiss: () => void;
  onAccountUpdated: () => void;
}

export function EditAccountModal({ visible, account, onDismiss, onAccountUpdated }: EditAccountModalProps) {
  const [displayName, setDisplayName] = useState('');
  const [isSaving, setIsSaving] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (visible) {
      setDisplayName(account?.name || '');
      setError('');
    }
  }, [visible, account]);

  const handleClose = () => {
    setDisplayName(account?.name || '');
    setError('');
    onDismiss();
  };

  const handleSave = async () => {
    if (!account?.id || !displayName.trim()) {
      return;
    }
    setIsSaving(true);
    setError('');
    try {
      const result = await apiClient.updateAccountDisplayName(account.id, {
        display_name: displayName.trim(),
      });
      if (result.success) {
        onAccountUpdated();
        handleClose();
        return;
      }
      setError(result.message || 'Failed to update account name.');
    } catch (err: any) {
      setError(err.message || 'Failed to update account name.');
    } finally {
      setIsSaving(false);
    }
  };

  return (
    <Modal
      visible={visible}
      onDismiss={handleClose}
      header="Edit Account Name"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={handleClose}>Cancel</Button>
            <Button
              variant="primary"
              onClick={handleSave}
              disabled={!account || !displayName.trim() || isSaving}
              loading={isSaving}
            >
              Save changes
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        <Alert type="info">
          This changes only the SaaS display name. The internal IAM role key and Secrets Manager path stay unchanged.
        </Alert>
        <FormField
          label="Account display name"
          description={account?.account_id ? `AWS account ID: ${account.account_id}` : undefined}
        >
          <Input
            value={displayName}
            onChange={({ detail }) => setDisplayName(detail.value)}
            placeholder="Enter account display name"
          />
        </FormField>
        {account?.role_name ? (
          <Box color="text-body-secondary" fontSize="body-s">
            Internal role remains: {account.role_name}
          </Box>
        ) : null}
        {error ? <Alert type="error">{error}</Alert> : null}
      </SpaceBetween>
    </Modal>
  );
}
