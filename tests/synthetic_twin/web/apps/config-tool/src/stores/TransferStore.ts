import { makeAutoObservable, runInAction } from 'mobx';
import { createTransfer, deleteTransfer, listTransfers, type ConfigTransfer, type CreateTransferInput } from '../api';

/** Config transfers of every org the user can see; the page shows the active org's. */
export class TransferStore {
  transfers: ConfigTransfer[] = [];
  loading = false;
  error: string | null = null;

  constructor() {
    makeAutoObservable(this);
  }

  forOrganization(organizationId: string | null): ConfigTransfer[] {
    return this.transfers.filter((t) => t.organizationId === organizationId);
  }

  async load(): Promise<void> {
    this.loading = true;
    this.error = null;
    try {
      const transfers = await listTransfers();
      runInAction(() => {
        this.transfers = transfers;
      });
    } catch (e) {
      runInAction(() => {
        this.error = (e as Error).message;
      });
    } finally {
      runInAction(() => {
        this.loading = false;
      });
    }
  }

  async create(input: CreateTransferInput): Promise<void> {
    await createTransfer(input);
    await this.load();
  }

  async remove(id: string): Promise<void> {
    await deleteTransfer(id);
    runInAction(() => {
      this.transfers = this.transfers.filter((t) => t.id !== id);
    });
  }
}

export const transferStore = new TransferStore();
