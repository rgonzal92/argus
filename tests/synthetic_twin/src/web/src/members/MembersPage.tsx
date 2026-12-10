import { useEffect, useState } from 'react';
import { Dialog } from '@progress/kendo-react-dialogs';
import { Button } from '@toolshed/shared/Button';
import { deleteMember, listMembers } from './api';

export function MembersPage() {
  const [members, setMembers] = useState<{ id: string; name: string }[]>([]);
  const [doomed, setDoomed] = useState<string | null>(null);
  useEffect(() => {
    listMembers().then(setMembers);
  }, []);
  return (
    <div>
      {members.map((m) => (
        <Button key={m.id} variant="danger" testId="delete-member" onClick={() => setDoomed(m.id)}>Delete {m.name}</Button>
      ))}
      <Dialog open={doomed !== null} title="Delete member?">
        <Button variant="danger" onClick={() => doomed && deleteMember(doomed)}>Delete</Button>
      </Dialog>
    </div>
  );
}
