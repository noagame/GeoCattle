import { createContext, useCallback, useContext, useSyncExternalStore } from 'react';
import { isQueuedWrite, queuedMessage, supportQueuedMessage, supportRequestsPath } from './mirror';
import { FarmDataCache } from './farmData';

let apiSession = { csrf: '' };
type ApiNotice = { type: 'connectivity'; connected: boolean }
  | { type: 'expired' }
  | { type: 'queued'; message: string };
const noticeListeners = new Set<(notice: ApiNotice) => void>();

export function subscribeApi(listener: (notice: ApiNotice) => void) {
  noticeListeners.add(listener);
  return () => { noticeListeners.delete(listener); };
}

function publishNotice(notice: ApiNotice) {
  for (const listener of noticeListeners) listener(notice);
}

export class ApiError extends Error {
  status: number;
  body: unknown;
  constructor(message: string, status: number, body?: unknown) { super(message); this.status = status; this.body = body; }
}
export function setApiSession(csrf: string) { apiSession = { csrf }; }
export function formatApiDetail(detail: unknown) {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map((error: { msg?: string; loc?: (string | number)[] } | null) =>
    `${Array.isArray(error?.loc) ? error.loc.slice(1).join('.') : 'Campo'}: ${error?.msg ?? 'valor inválido'}`).join(' · ');
  return '';
}
async function apiResponse(path: string, init: RequestInit = {}, session = apiSession): Promise<Response> {
  const isWrite = init.method && !['GET', 'HEAD'].includes(init.method);
  const isCurrent = () => session === apiSession && !init.signal?.aborted;
  let response: Response;
  try {
    response = await fetch(`/api/v1${path}`, {
      ...init, credentials: 'same-origin', headers: {
        ...(init.body ? { 'Content-Type': 'application/json' } : {}),
        ...(isWrite && session.csrf ? { 'X-CSRF-Token': session.csrf } : {}), ...init.headers,
      },
    });
  } catch {
    if (isCurrent()) publishNotice({ type: 'connectivity', connected: false });
    throw new ApiError('No se pudo conectar con el servidor local. Comprueba la conexión a la red del predio.', 0);
  }
  if (isCurrent()) publishNotice({ type: 'connectivity', connected: response.status < 500 });
  if (!response.ok) {
    let detail = `La solicitud no se pudo completar (${response.status}).`;
    let errorBody: unknown;
    try {
      const body = await response.json();
      errorBody = body;
      detail = formatApiDetail(body.detail) || detail;
    } catch { /* Error de infraestructura sin JSON: se conserva la descripción HTTP. */ }
    if (response.status === 401 && !path.startsWith('/auth/') && isCurrent()) publishNotice({ type: 'expired' });
    throw new ApiError(detail, response.status, errorBody);
  }
  return response;
}
export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const session = apiSession;
  const response = await apiResponse(path, init, session);
  if (response.status === 204) return undefined as T;
  const result = await response.json();
  if (response.status === 202 && session === apiSession && !init?.signal?.aborted && isQueuedWrite(result)) {
    publishNotice({ type: 'queued', message: path === supportRequestsPath ? supportQueuedMessage : queuedMessage });
  }
  return result as T;
}
export async function downloadFile(path: string, fallbackFilename: string) {
  const response = await apiResponse(path);
  const filename = response.headers.get('Content-Disposition')?.match(/filename="([^"]+)"/)?.[1] ?? fallbackFilename;
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
export const write = <T,>(path: string, body: unknown, method = 'POST') => api<T>(path, { method, body: JSON.stringify(body) });
export const createFarmDataCache = () => new FarmDataCache((path, signal) => api(path, { signal }));
export const FarmDataContext = createContext(createFarmDataCache());
const unsubscribeIdle = () => {};

export function useData<T>(path: string | null, interval = 0, contextKey = '') {
  const cache = useContext(FarmDataContext);
  const subscribe = useCallback((listener: () => void) =>
    path ? cache.subscribe(path, contextKey, interval, listener) : unsubscribeIdle, [cache, path, contextKey, interval]);
  const getSnapshot = useCallback(() => cache.snapshot<T>(path, contextKey), [cache, path, contextKey]);
  const snapshot = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  const reload = useCallback(() => { if (path) cache.reload(path, contextKey); }, [cache, path, contextKey]);
  return { ...snapshot, reload };
}
export function message(error: unknown) { return error instanceof Error ? error.message : 'La operación no se pudo completar.'; }
export function date(value?: string | null) {
  if (!value) return 'Sin registro';
  const instant = new Date(value);
  return Number.isNaN(instant.getTime()) ? value : new Intl.DateTimeFormat('es-CL', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', timeZone: 'America/Santiago' }).format(instant);
}
export function age(seconds: number | null | undefined) {
  if (seconds == null) return 'Sin posición';
  if (seconds < 60) return 'Hace menos de 1 min';
  if (seconds < 3600) return `Hace ${Math.floor(seconds / 60)} min`;
  if (seconds < 86400) return `Hace ${Math.floor(seconds / 3600)} h`;
  return `Hace ${Math.floor(seconds / 86400)} d`;
}
export function query(values: Record<string, string>) {
  const params = new URLSearchParams();
  Object.entries(values).forEach(([key, value]) => { if (value) params.set(key, value); });
  return params.toString() ? `?${params.toString()}` : '';
}

export type OwnerExportPeriod = { days: '7' | '30' } | { start: string; end: string };
export function ownerExportPath(kind: 'metricas' | 'dispositivos' | 'telemetria' | 'diario' | 'alertas' | 'general', period: OwnerExportPeriod,
  format: 'json' | 'csv' | 'xlsx' = 'json') {
  return `/v3/owner-exports/${kind}${query({ ...period, format })}`;
}
