import { useParams } from 'react-router-dom';
import { getMember } from './api';

export function MemberPage() {
  const { memberId } = useParams();
  getMember(memberId ?? '');
  return <article data-testid="member-detail" />;
}
