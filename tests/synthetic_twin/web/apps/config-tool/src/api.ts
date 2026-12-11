import { http } from './http';

export interface ConfigTransfer {
  id: string;
  organizationId: string;
  name: string;
  presetId: string;
  sourceUnitId: string;
  targetUnitIds: string[];
  status: string;
  createdAt: string;
  createdBy: string;
}

export interface ConfigPreset {
  id: string;
  name: string;
  model: string;
  description: string;
  airflowLimit: number;
  fanSpeed: number;
  ecoMode: boolean;
  updatedAt: string;
}

export interface CreateTransferInput {
  organizationId: string;
  name: string;
  presetId: string;
}

/** Every org's transfers; the page shows the active org's. */
export function listTransfers(): Promise<ConfigTransfer[]> {
  return http.get<ConfigTransfer[]>('/api/config-transfers');
}

export function getTransfer(id: string): Promise<ConfigTransfer> {
  return http.get<ConfigTransfer>(`/api/config-transfers/${id}`);
}

export function createTransfer(input: CreateTransferInput): Promise<ConfigTransfer> {
  return http.post<ConfigTransfer>('/api/config-transfers', input);
}

export function deleteTransfer(id: string): Promise<void> {
  return http.delete(`/api/config-transfers/${id}`);
}

export function listPresets(): Promise<ConfigPreset[]> {
  return http.get<ConfigPreset[]>('/api/config-presets');
}
