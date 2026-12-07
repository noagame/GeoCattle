import type { Capability, User } from './types';

// La tabla rol → permisos vive en el backend (`farm_access.py`) y llega en `user.capabilities`.
// Este módulo solo traduce esos permisos a las páginas que la navegación muestra.
export const accessPages = ['hardware', 'overview', 'animals', 'devices', 'geofences', 'events', 'operations', 'settings',
  'admin', 'owners', 'users', 'farms', 'team', 'changes', 'health', 'reports', 'export', 'gateways',
  'profile', 'notices', 'audit', 'support', 'support-admin', 'submissions', 'connections'] as const;
export type AccessPage = (typeof accessPages)[number];

export function can(user: Pick<User, 'capabilities'> | undefined | null, capability: Capability) {
  return !!user?.capabilities?.includes(capability);
}

const farmManagerPages: AccessPage[] = ['hardware', 'devices', 'gateways', 'geofences', 'team', 'changes', 'operations', 'settings', 'audit', 'export'];

export function allowedPages(user: Pick<User, 'capabilities' | 'farm_id'>, options: { replica: boolean }) {
  const pages = new Set<AccessPage>(['profile', 'support']);
  const hasFarm = !!user.farm_id;
  if (options.replica) pages.add('submissions');
  if (hasFarm) pages.add('notices');
  if (can(user, 'platform.admin')) {
    (['admin', 'owners', 'users', 'audit', 'farms'] as AccessPage[]).forEach(page => pages.add(page));
    if (!hasFarm) pages.add('support-admin');
    if (options.replica) pages.add('connections');
  }
  if (can(user, 'farm.manage')) pages.add('farms');
  if (hasFarm) {
    (['overview', 'animals', 'events'] as AccessPage[]).forEach(page => pages.add(page));
    if (can(user, 'reports.herd')) { pages.add('health'); pages.add('reports'); }
    if (can(user, 'farm.manage')) farmManagerPages.forEach(page => pages.add(page));
    if (can(user, 'changes.propose')) pages.add('changes');
  }
  return pages;
}
