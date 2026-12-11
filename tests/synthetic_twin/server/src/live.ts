/** unitStatusUpdated: the live unit is re-sent every 2.5 s with a small, repeating supply-temperature wobble (its
 * status never changes on its own), and any unit is sent at once when its status or live fields change. */
import { publish, UNIT_STATUS } from './pubsub';
import { LIVE_UNIT_ID, state, type Unit } from './state';

export function publishUnit(unit: Unit): void {
  publish(UNIT_STATUS, { unitStatusUpdated: structuredClone(unit) });
}

const WOBBLE = [0, 0.1, 0.2, 0.1, 0, -0.1, -0.2, -0.1];

export function startStatusTicker(): NodeJS.Timeout {
  let tick = 0;
  let last = 0;
  return setInterval(() => {
    const unit = state.units[LIVE_UNIT_ID];
    if (!unit) return;
    tick += 1;
    const w = WOBBLE[tick % WOBBLE.length];
    unit.supplyTempC = Math.round((unit.supplyTempC - last + w) * 10) / 10;
    last = w;
    publishUnit(unit);
  }, 2500);
}
