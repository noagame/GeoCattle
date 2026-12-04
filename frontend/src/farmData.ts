type Snapshot<T = unknown> = { data: T | null; error: string; loading: boolean };
type Listener = () => void;
type Entry = {
  path: string;
  snapshot: Snapshot;
  listeners: Map<Listener, number>;
  interval: number;
  timer?: ReturnType<typeof setInterval>;
  request?: AbortController;
  reloadPending?: boolean;
};

const pending: Snapshot<never> = { data: null, error: '', loading: true };
const idle: Snapshot<never> = { data: null, error: '', loading: false };
const queryKey = (path: string, context: string) => JSON.stringify([path, context]);

// Each instance belongs to one authenticated context. Entries live while a query is observed.
export class FarmDataCache {
  private entries = new Map<string, Entry>();
  private paused = false;
  private disposed = false;

  constructor(private readonly load: (path: string, signal: AbortSignal) => Promise<unknown>) {}

  snapshot<T>(path: string | null, context: string): Snapshot<T> {
    return path ? (this.entries.get(queryKey(path, context))?.snapshot as Snapshot<T> | undefined) ?? pending : idle;
  }

  subscribe(path: string, context: string, interval: number, listener: Listener) {
    if (this.disposed) return () => {};
    const key = queryKey(path, context);
    const previous = this.entries.get(key);
    const entry: Entry = previous ?? { path, snapshot: pending, listeners: new Map(), interval: 0 };
    this.entries.set(key, entry);
    entry.listeners.set(listener, interval);
    this.updateTimer(entry);
    if (!previous) void this.fetch(entry);

    return () => {
      entry.listeners.delete(listener);
      this.updateTimer(entry);
      // A resubscription in the same commit can keep its snapshot and in-flight request.
      if (!entry.listeners.size) queueMicrotask(() => {
        if (entry.listeners.size || this.entries.get(key) !== entry) return;
        this.entries.delete(key);
        this.cancelRequest(entry);
      });
    };
  }

  reload(path: string, context: string) {
    const entry = this.entries.get(queryKey(path, context));
    if (!entry || !entry.listeners.size || this.paused || entry.reloadPending) return;
    entry.reloadPending = true;
    this.cancelRequest(entry);
    queueMicrotask(() => {
      entry.reloadPending = false;
      void this.fetch(entry);
    });
  }

  setPaused(paused: boolean) {
    if (this.disposed || this.paused === paused) return;
    this.paused = paused;
    for (const entry of this.entries.values()) {
      this.updateTimer(entry);
      if (paused) this.cancelRequest(entry);
      else void this.fetch(entry);
    }
  }

  dispose() {
    this.disposed = true;
    const entries = this.entries;
    this.entries = new Map();
    for (const entry of entries.values()) {
      this.updateTimer(entry);
      this.cancelRequest(entry);
      for (const listener of entry.listeners.keys()) listener();
    }
  }

  private updateTimer(entry: Entry) {
    let interval = 0;
    if (!this.paused && !this.disposed) {
      for (const requested of entry.listeners.values()) {
        if (requested > 0 && (!interval || requested < interval)) interval = requested;
      }
    }
    if (entry.interval === interval) return;
    clearInterval(entry.timer);
    entry.interval = interval;
    entry.timer = interval ? setInterval(() => { void this.fetch(entry); }, interval) : undefined;
  }

  private cancelRequest(entry: Entry) {
    entry.request?.abort();
    entry.request = undefined;
  }

  private publish(entry: Entry, snapshot: Snapshot) {
    entry.snapshot = snapshot;
    for (const listener of entry.listeners.keys()) listener();
  }

  private async fetch(entry: Entry) {
    if (this.disposed || this.paused || !entry.listeners.size || entry.request || entry.reloadPending) return;
    const request = new AbortController();
    entry.request = request;
    if (!entry.snapshot.loading || entry.snapshot.error) {
      this.publish(entry, { ...entry.snapshot, loading: true, error: '' });
    }
    let snapshot: Snapshot;
    try {
      const data = await this.load(entry.path, request.signal);
      snapshot = { data, error: '', loading: false };
    } catch (error) {
      snapshot = { data: entry.snapshot.data, error: error instanceof Error ? error.message : 'Ocurrió un error.', loading: false };
    }
    if (entry.request !== request) return;
    entry.request = undefined;
    this.publish(entry, snapshot);
  }
}
