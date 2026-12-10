import { http } from './http';

export const listMembers = () => http.get('/api/members');

export function getMember(id: string) {
  return http.get(`/api/members/${id}`);
}

export function deleteMember(id: string) {
  return http.delete(`/api/members/${id}`);
}

export async function createMember(name: string) {
  return fetch('/api/members', { method: 'POST', body: JSON.stringify({ name }) });
}
