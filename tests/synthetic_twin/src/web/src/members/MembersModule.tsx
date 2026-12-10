import { useRoutes } from 'react-router-dom';
import { memberRoutes } from './routes';

export function MembersModule() {
  return useRoutes(memberRoutes);
}
