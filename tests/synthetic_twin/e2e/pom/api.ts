import type { APIRequestContext } from '@playwright/test';

/** Creates a unit through the device service and returns its id. */
export async function createUnit(request: APIRequestContext): Promise<string> {
  const res = await request.post('/api/units', { data: { name: 'E2E unit', zone: 'Z1', airflowLimit: 120 } });
  return (await res.json()).id;
}

/** Removes a unit a test created. */
export async function deleteUnit(request: APIRequestContext, unitId: string): Promise<void> {
  await request.delete(`/api/units/${unitId}`);
}
