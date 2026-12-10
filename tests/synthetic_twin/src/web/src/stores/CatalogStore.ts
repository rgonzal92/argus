import { makeAutoObservable } from 'mobx';

export class CatalogStore {
  filter = '';
  pageSize = 25;

  constructor() {
    makeAutoObservable(this);
  }

  setFilter(value: string) {
    this.filter = value;
  }
}
