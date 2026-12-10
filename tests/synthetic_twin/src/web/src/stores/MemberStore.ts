import { makeAutoObservable } from 'mobx';
import { http } from '@toolshed/members/http';

export class MemberStore {
  name = '';
  count = 0;

  constructor() {
    makeAutoObservable(this);
  }

  load = async (id: string) => {
    this.name = (await http.get(`/api/members/${id}`)).name;
  };

  async refresh() {
    this.count = (await http.get('/api/members')).length;
  }
}
