import { accessPages, type AccessPage } from './access';
import type { UsbCollar } from './types';

export type MapFocus = { latitude: number; longitude: number; label: string; observed_at?: string | null };
type PublicPage = 'enrol' | 'reset';

export type RouteTarget = AccessPage | ''
  | { page: 'changes'; request: string }
  | { page: 'reports'; animal: string }
  | { page: 'overview'; focus: MapFocus }
  | { page: 'devices'; collar: UsbCollar }
  | { page: 'health'; drafts: true }
  | { page: 'support'; kind: 'change_email' }
  | { page: PublicPage; token: string; legacy?: boolean };

function readPublicToken(fragment: string, page: PublicPage) {
  if (fragment.startsWith(`${page}?`)) return new URLSearchParams(fragment.slice(page.length + 1)).get('token') ?? '';
  if (fragment.startsWith(`${page}=`)) {
    try { return decodeURIComponent(fragment.slice(page.length + 1)); } catch { return ''; }
  }
  return '';
}

function readMapFocus(query: URLSearchParams): MapFocus | null {
  const lat = query.get('lat');
  const lng = query.get('lng');
  if (!lat?.trim() || !lng?.trim()) return null;
  const latitude = Number(lat);
  const longitude = Number(lng);
  if (!Number.isFinite(latitude) || !Number.isFinite(longitude)
      || Math.abs(latitude) > 90 || Math.abs(longitude) > 180) return null;
  return { latitude, longitude, label: (query.get('label') || 'Posición seleccionada').slice(0, 120), observed_at: query.get('at') };
}

function readUsbCollar(query: URLSearchParams): UsbCollar | undefined {
  const hardware_id = query.get('usb_collar') ?? '';
  const interval_seconds = Number(query.get('interval'));
  if (/^[A-Za-z0-9_-]{1,16}$/.test(hardware_id) && Number.isInteger(interval_seconds)
      && interval_seconds >= 30 && interval_seconds <= 86400) return { hardware_id, interval_seconds };
}

export function parseRoute(hash: string) {
  const fragment = hash.replace(/^#/, '');
  const [pageName, params] = fragment.split('?', 2);
  const query = new URLSearchParams(params);
  const page = accessPages.find(candidate => candidate === pageName) ?? 'overview';
  return {
    fragment, pageName, page,
    requestId: query.get('request'),
    reportAnimal: query.get('animal') ?? '',
    mapFocus: readMapFocus(query),
    usbCollar: readUsbCollar(query),
    showDrafts: query.has('drafts'),
    changeEmail: fragment === 'support?kind=change_email',
    enrolToken: readPublicToken(fragment, 'enrol'),
    resetToken: readPublicToken(fragment, 'reset'),
  };
}

export function formatRoute(target: RouteTarget): string {
  if (typeof target === 'string') return target ? `#${target}` : '';
  switch (target.page) {
    case 'changes': return `#changes?request=${encodeURIComponent(target.request)}`;
    case 'reports': return `#reports?animal=${encodeURIComponent(target.animal)}`;
    case 'overview': {
      const { latitude, longitude, label, observed_at } = target.focus;
      const query = new URLSearchParams({ lat: String(latitude), lng: String(longitude), label });
      if (observed_at) query.set('at', observed_at);
      return `#overview?${query}`;
    }
    case 'devices': {
      const query = new URLSearchParams({ usb_collar: target.collar.hardware_id, interval: String(target.collar.interval_seconds) });
      return `#devices?${query}`;
    }
    case 'health': return '#health?drafts';
    case 'support': return '#support?kind=change_email';
    case 'enrol':
    case 'reset':
      return `#${target.page}${target.legacy ? '=' : '?token='}${encodeURIComponent(target.token)}`;
  }
}
