/** A tiny in-process publish/subscribe whose subscriptions are async iterators, as graphql-js `subscribe` wants. */
type Listener = (payload: unknown) => void;

const topics = new Map<string, Set<Listener>>();

export function publish(topic: string, payload: unknown): void {
  for (const listener of topics.get(topic) ?? []) listener(payload);
}

export function subscribe<T>(topic: string, filter: (payload: T) => boolean = () => true): AsyncIterableIterator<T> {
  const queue: T[] = [];
  const waiting: Array<(r: IteratorResult<T>) => void> = [];
  let done = false;
  const listener: Listener = (payload) => {
    const p = payload as T;
    if (done || !filter(p)) return;
    const next = waiting.shift();
    if (next) next({ value: p, done: false });
    else queue.push(p);
  };
  const set = topics.get(topic) ?? new Set<Listener>();
  set.add(listener);
  topics.set(topic, set);
  const finish = (): Promise<IteratorResult<T>> => {
    done = true;
    set.delete(listener);
    queue.length = 0;
    for (const w of waiting.splice(0)) w({ value: undefined, done: true });
    return Promise.resolve({ value: undefined, done: true });
  };
  return {
    next: () =>
      queue.length
        ? Promise.resolve({ value: queue.shift() as T, done: false })
        : done
          ? Promise.resolve({ value: undefined, done: true })
          : new Promise((resolve) => waiting.push(resolve)),
    return: finish,
    throw: (err?: unknown) => finish().then(() => Promise.reject(err)),
    [Symbol.asyncIterator]() {
      return this;
    },
  };
}

export const UNIT_STATUS = 'unitStatusUpdated';
export const COMMAND_UPDATED = 'commandUpdated';
