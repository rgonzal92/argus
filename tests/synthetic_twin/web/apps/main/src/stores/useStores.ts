import { fleetStore } from './FleetStore';
import { sessionStore } from './SessionStore';

const stores = { sessionStore, fleetStore };

/** The main module's MobX stores (module singletons); read them inside `observer` components. */
export function useStores() {
  return stores;
}
