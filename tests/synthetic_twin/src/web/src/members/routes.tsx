import { MemberPage } from './MemberPage';
import { MembersPage } from './MembersPage';

export const memberRoutes = [
  { path: '/members', element: <MembersPage /> },
  { path: '/members/:memberId', element: <MemberPage /> },
];
