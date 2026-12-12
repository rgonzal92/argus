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
