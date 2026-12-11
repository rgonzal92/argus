/** Live commands: Queued -> Running (after 1 s) -> Done or Failed, 3 to 8 s in all, pushed on commandUpdated. Only
 * the live unit (or the test-bench group holding just it) may be targeted. */
import { badInput } from './errors';
import { publishUnit } from './live';
import { COMMAND_UPDATED, publish } from './pubsub';
import {
  addActivity, DEVICE_SERVICE, LIVE_GROUP_ID, LIVE_UNIT_ID, log, nextId, nowIso, state, unitsOfTarget,
  type Command,
} from './state';

export interface SendCommandInput {
  organizationId: string;
  entityType: string;
  targetId: string;
  command: string;
  value?: string | null;
}
export interface Actor { username: string; source: string }

/** The command that always fails, so the Failed path can be seen. */
const FAILING_COMMAND = 'Firmware update';
let sent = 0;

const publishCommand = (cmd: Command): void => publish(COMMAND_UPDATED, { commandUpdated: { ...cmd } });

export function sendCommand(input: SendCommandInput, actor: Actor): Command {
  const target =
    input.entityType === 'Unit' ? state.units[input.targetId]
    : input.entityType === 'Group' ? state.groups[input.targetId]
    : undefined;
  const allowed =
    (input.entityType === 'Unit' && input.targetId === LIVE_UNIT_ID) ||
    (input.entityType === 'Group' && input.targetId === LIVE_GROUP_ID);
  if (!allowed || !target || target.organizationId !== input.organizationId) {
    throw badInput(`Live commands may only target ${LIVE_UNIT_ID}`);
  }
  if (!input.command?.trim()) throw badInput('Choose a command');
  sent += 1;
  const now = nowIso();
  const cmd: Command = {
    id: nextId('cmd'),
    organizationId: input.organizationId,
    entityType: input.entityType,
    targetId: input.targetId,
    command: input.command,
    value: input.value ?? null,
    status: 'Queued',
    sentAt: now,
    updatedAt: now,
    sentBy: actor.username,
  };
  state.commands[cmd.id] = cmd;
  log(DEVICE_SERVICE, `INFO command ${cmd.id} ${cmd.command} queued for ${cmd.targetId}`);
  publishCommand(cmd);
  const total = 3000 + ((sent * 1777) % 5001); // 3 to 8 s, different for each command, no randomness
  setTimeout(() => run(cmd.id), 1000);
  setTimeout(() => finish(cmd.id, actor), total);
  return { ...cmd };
}

function run(id: string): void {
  const cmd = state.commands[id];
  if (!cmd || cmd.status !== 'Queued') return;
  cmd.status = 'Running';
  cmd.updatedAt = nowIso();
  log(DEVICE_SERVICE, `INFO command ${cmd.id} running`);
  publishCommand(cmd);
}

function finish(id: string, actor: Actor): void {
  const cmd = state.commands[id];
  if (!cmd || (cmd.status !== 'Queued' && cmd.status !== 'Running')) return;
  const failed = cmd.command === FAILING_COMMAND;
  cmd.status = failed ? 'Failed' : 'Done';
  cmd.updatedAt = nowIso();
  const units = unitsOfTarget(`${cmd.entityType === 'Group' ? 'group' : 'unit'}:${cmd.targetId}`, cmd.organizationId);
  if (!failed && cmd.command === 'Set mode' && cmd.value) for (const u of units) u.mode = cmd.value;
  log(
    DEVICE_SERVICE,
    failed ? `WARN command ${cmd.id} failed: ${cmd.targetId} rejected ${cmd.command}` : `INFO command ${cmd.id} done`,
  );
  addActivity({
    organizationId: cmd.organizationId,
    entityType: 'Commands',
    entityId: cmd.id,
    action: `${cmd.command}${cmd.value ? ` ${cmd.value}` : ''} on ${cmd.targetId}`,
    outcome: cmd.status,
    actor: actor.username,
    source: actor.source,
  });
  publishCommand(cmd);
  for (const u of units) publishUnit(u);
}
