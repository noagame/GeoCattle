import type { User } from './types';
import type { DraftAction, MirrorInfo, QueuedWrite, SubmissionStatus } from './v3types';

export const mirrorPollInterval = 15_000;
export const queuedMessage = 'Enviado al campo · se aplicará cuando el PC se conecte';
export const supportRequestsPath = '/auth/support-requests';
export const supportQueuedMessage = 'Solicitud enviada al PC del campo. Aparecerá cuando se sincronice. Sigue su estado en Mis envíos.';
export const fieldOnlyMessage = 'Se gestiona en el PC del campo';
export const supportReplicaMessage = 'Puedes enviar solicitudes desde aquí: se registran en el PC del campo al sincronizar y su estado se sigue en Mis envíos.';

export type WriteFeature = 'farm' | 'hardware' | 'account' | 'admin' | 'change' | 'decision' | 'draft' | 'notice_read' | 'support_request' | DraftAction;

export function isDraftAction(action: string): action is DraftAction {
  return action === 'animal_profile' || action === 'health_record' || action === 'health_schedule';
}

// Intersects with the existing application permissions at each call site.
export function canWrite(mode: MirrorInfo['mode'] | undefined, role: User['role'] | undefined, feature: WriteFeature) {
  if (!mode || !role) return false;
  if (mode !== 'replica' || feature === 'notice_read' || feature === 'support_request') return true;
  if (role === 'admin') return feature === 'admin' || feature === 'change' || feature === 'decision' || isDraftAction(feature);
  return role === 'veterinarian' && (feature === 'draft' || isDraftAction(feature));
}

export function isQueuedWrite(value: unknown): value is QueuedWrite {
  if (!value || typeof value !== 'object') return false;
  const result = value as Partial<QueuedWrite>;
  return result.queued === true && result.status === 'queued' && typeof result.outbox_id === 'string';
}

export const submissionLabels: Record<SubmissionStatus, string> = {
  queued: 'En cola para el campo',
  delivered: 'Recibido por el campo',
  applied: 'Aplicado',
  pending_owner: 'Pendiente del dueño',
  rejected: 'Rechazado',
  conflict: 'Conflicto: revisa tus borradores',
  failed: 'Falló al aplicar',
};

const chileDateTime = new Intl.DateTimeFormat('es-CL', {
  timeZone: 'America/Santiago', hourCycle: 'h23', day: '2-digit', month: '2-digit', year: 'numeric',
  hour: '2-digit', minute: '2-digit', second: '2-digit',
});

export function fieldDateTime(value: string) {
  return chileDateTime.format(Date.parse(value));
}

export function durationText(seconds: number) {
  if (seconds < 60) return 'Menos de 1 min';
  const minutes = Math.floor(seconds / 60);
  const parts = [[Math.floor(minutes / 1440), 'd'], [Math.floor(minutes / 60) % 24, 'h'], [minutes % 60, 'min']] as const;
  return parts.filter(([amount]) => amount).map(([amount, unit]) => `${amount} ${unit}`).join(' ');
}

export function freshnessText(info: MirrorInfo) {
  if (info.mode !== 'replica') return '';
  if (!info.heartbeat_at) return 'Campo sin conexión · esperando el primer registro';
  const heartbeat = fieldDateTime(info.heartbeat_at);
  return info.field_online ? `Datos del campo al ${heartbeat}`
    : `Campo sin conexión desde ${heartbeat} · mostrando lo último recibido`;
}
