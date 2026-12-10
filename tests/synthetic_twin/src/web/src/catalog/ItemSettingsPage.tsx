import { useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Drawer } from '@progress/kendo-react-layout';
import { useCapabilities } from '@toolshed/shell/useCapabilities';
import { useRequestRepairMutation, useUpdateLoanLimitsMutation } from '@toolshed/graphql/generated';
import { Button } from '@toolshed/shared/Button';
import { Visibility } from '@toolshed/types';

const SettingsPage = () => {
  const [params] = useSearchParams();
  const [section, setSection] = useState(params.get('section') ?? 'loans/limits');
  const [helpOpen, setHelpOpen] = useState(false);
  const capabilities = useCapabilities();
  const [saveLimits] = useUpdateLoanLimitsMutation();
  const [requestRepair] = useRequestRepairMutation();
  const submit = (maxLoans: number) => {
    if (maxLoans < 0) throw new Error('negative limit');
    return saveLimits({ variables: { input: { maxLoans, loanDays: 14, visibility: Visibility.Public } } });
  };
  return (
    <div>
      <nav data-testid="settings-tree">
        <button onClick={() => setSection('loans/limits')}>Limits</button>
        <button onClick={() => setSection('loans/fees')}>Fees</button>
        <button onClick={() => setSection('visibility')}>Visibility</button>
      </nav>
      {section === 'loans/limits' && capabilities.canEditLimits && (
        <Button variant="danger" testId="save-limits" onClick={() => submit(5)}>Save</Button>
      )}
      <Button variant="ghost" onClick={() => requestRepair({ variables: { input: { note: 'loose handle' } } })}>Request repair</Button>
      <Drawer expanded={helpOpen} open={helpOpen} onClose={() => setHelpOpen(false)} />
    </div>
  );
};

export default SettingsPage;
