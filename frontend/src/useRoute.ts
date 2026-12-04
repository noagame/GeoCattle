import { useMemo, useSyncExternalStore } from 'react';
import { formatRoute, parseRoute, type RouteTarget } from './route';

function subscribe(listener: () => void) {
  window.addEventListener('hashchange', listener);
  return () => window.removeEventListener('hashchange', listener);
}

const readHash = () => location.hash;

export function useRoute() {
  const hash = useSyncExternalStore(subscribe, readHash);
  return useMemo(() => parseRoute(hash), [hash]);
}

export function navigateTo(target: RouteTarget) {
  location.hash = formatRoute(target);
}
