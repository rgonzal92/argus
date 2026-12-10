import { makeObservable, observable, action } from 'mobx';

export class BranchStore {
  current = 'north';

  constructor() {
    makeObservable(this, { current: observable, switchTo: action });
  }

  switchTo(branch: string) {
    this.current = branch;
    localStorage.setItem('toolshed.branch', branch);
  }

  refresh() {}
}
