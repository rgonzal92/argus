const token = () => sessionStorage.getItem('members.token') ?? '';
const call = (method: string, path: string) =>
  fetch(path, { method, headers: { Authorization: `Bearer ${token()}` } }).then((r) => r.json());

export const http = { get: (p: string) => call('GET', p), delete: (p: string) => call('DELETE', p) };
