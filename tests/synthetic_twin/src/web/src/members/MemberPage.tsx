import { useParams } from 'react-router-dom';
import { useStores } from '@toolshed/stores/useStores';
import { getMember } from './api';

export function MemberPage() {
  const { memberId } = useParams();
  const { memberStore } = useStores();
  getMember(memberId ?? '');
  return <article data-testid="member-detail" data-name={memberStore.name} />;
}
