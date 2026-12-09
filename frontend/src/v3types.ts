import type { Animal, Device } from './types';
export type Role = 'admin' | 'owner' | 'worker' | 'veterinarian';
export type Farm = { id: string; name: string; rup?: string | null; address?: string | null; active?: boolean; environment?: string; account_id?: string; role?: Role };
export type Owner = { id: string; account_id?: string; email?: string; username?: string; full_name?: string; display_name?: string; active?: boolean; max_farms?: number };
export type Member = { id: string; user_id: string; full_name?: string; email?: string; username?: string; role_code: 'worker' | 'veterinarian'; active?: boolean };
export type Trust = { id: string; membership_id: string; action: string; revoked_at?: string | null; valid_to?: string | null };
export type InvitationMailStatus = 'manual' | 'pending' | 'sent' | 'failed' | 'expired' | 'cancelled';
export type Invitation = {
  id: string; email: string; role_code: string; created_at?: string; expires_at?: string;
  status?: string; accepted_at?: string | null; revoked_at?: string | null; invitation_token?: string;
  farm_names?: string[]; invitation_url?: string; invitation_public_url?: string; delivery?: 'manual' | 'queued';
  email_status?: InvitationMailStatus; acceptance_email_status?: InvitationMailStatus | null;
};
export type Change = { id: string; action: string; animal_id?: string | null; device_id?: string | null; status?: string; created_at?: string; requested_at?: string; requester_name?: string; full_name?: string; requested_by?: string; payload: Record<string, unknown>; diio?: string; decision?: string; reason?: string; applied_at?: string | null };
export type MirrorInfo = { mode: 'off' } | {
  mode: 'replica' | 'field'; source_environment: string; heartbeat_at: string | null; field_online: boolean;
};
export type QueuedWrite = { queued: true; outbox_id: string; status: 'queued' };
export type SubmissionStatus = 'queued' | 'delivered' | 'applied' | 'pending_owner' | 'rejected' | 'conflict' | 'failed';
export type MirrorSubmission = {
  outbox_id: string; kind: 'admin_order' | 'remote_change' | 'draft_revision' | 'support_request'; created_at: string;
  farm_id: string | null; status: SubmissionStatus; result?: { reason?: string; detail?: unknown } | null;
};
export type MirrorConnection = {
  started_at: string; last_received_at: string; online: boolean; disconnected_at: string | null; reconnected_at: string | null;
  connected_seconds: number; disconnected_seconds: number | null;
};
export type DraftAction = 'animal_profile' | 'health_record' | 'health_schedule';
export type ChangeDraft = {
  id: string; action: DraftAction; animal_id: string | null; payload: Record<string, unknown>;
  version: number; status: 'draft' | 'submitted' | 'discarded' | 'pending_sync'; updated_at: string;
  expected_version?: number;
  conflict_of?: string | null; pending_operation?: 'save' | 'submit' | 'discard';
};
export type Gateway = { id: string; name: string; gateway_eui: string | null; node_id?: 1 | 2 | null; status: 'installed' | 'maintenance' | 'retired'; version: number; longitude?: number | null; latitude?: number | null; last_seen_at?: string | null; installed_at?: string | null; archived_at?: string | null; archived_by?: string | null; reception_count?: number };
export type GatewayReception = { telemetry_id: string; gateway_id: string; hardware_id: string; observed_at: string; reception_at: string; server_received_at: string; rssi_dbm: number | string | null; snr_db: number | string | null; device_id: string; animal_id: string | null; source: string };
export type ClinicalEvent = { id: string; effective?: boolean; recorded_by?: string; author_name?: string; treatments?: Treatment[]; event_type: string; description?: string; diagnosis?: string | null; operation?: string; target_event_id?: string | null; occurred_at?: string; created_at?: string; created_by?: string };
export type Treatment = {
  id: string; health_event_id: string; product_name: string; dose_value?: number | string;
  dose_unit?: string; route?: string; administered_at?: string;
  withdrawal_meat_until?: string | null; withdrawal_milk_until?: string | null;
  product_registration?: string | null; batch_number?: string | null; withdrawal_basis?: string | null;
};
export type Schedule = { id: string; effective?: boolean; kind: string; description: string; due_at: string; operation?: string; target_schedule_id?: string | null; completed_event_id?: string | null; created_at?: string };
export type Measurement = { id: string; measured_at?: string; observed_at?: string; weight_kg?: number | null; height_cm?: number | null };
export type AnimalRecord = { animal: Omit<Animal, 'status'> & { status: string; breed?: string; color?: string; sex?: string; birth_date?: string | null; lifecycle_status?: string; version?: number; row_version?: number }; health_events: ClinicalEvent[]; treatments: Treatment[]; schedules: Schedule[]; measurements: Measurement[]; reports: { id: string; description: string; reported_at?: string; occurred_at?: string; created_at?: string }[]; pending: Change[] };
export type KpiFarmOption = { id: string; name: string; account_id: string | null };
export type Kpis = { generated_at?: string; usage_period?: { start: string; end: string }; period?: { start: string; end: string }; farm_options?: KpiFarmOption[]; inventoried_devices?: number; usage_24h?: {request_bytes:number; response_bytes:number; p95_ms:number|null}; instance_resources?: {database_bytes:number; disk_free_bytes:number; load_1m:number|null; api_rss_bytes:number|null}; users: number; animals: number; farms: number; sectors: number; installed_devices: number; software_modules: number; alerts_by_day: { day: string; count: number }[]; requests: number; error_requests: number; accounts: { id: string; display_name: string }[] };
export type Profile = { id: string; username: string; email?: string; full_name: string; phone?: string | null };
export type UserNotice = { id: string; title?: string; body?: string; message?: string; read_at?: string | null; created_at?: string; status?: string; channel?: string; request_id?: string | null };
export type ActivityCounts = { unread_notices: number; pending_changes: number; unread_support: number; pending_support: number };

type OwnerExportContext = {
  farm_id: string; farm_name: string; environment: string; origin: 'Físico' | 'Simulado';
  timezone: string; start: string; end: string; generated_at: string;
};
export type OwnerMetric = {
  code: string; name: string; value: number | null; unit: string; target: string;
  status: 'Sí' | 'No' | 'Sin datos'; numerator: number | null; denominator: number | null;
  window: string; method: string; observation: string; secondary_value: number | null; secondary_label: string | null;
};
export type OwnerMetricsExport = OwnerExportContext & { metrics: OwnerMetric[] };
type ExportAsset = {
  id: string; name: string; status: string; installed_at: string | null;
  withdrawn_at: string | null; withdrawal_reason: string | null;
};
export type OwnerCollar = ExportAsset & {
  hardware_id: string; dev_eui: string | null; transport: string; firmware_version: string | null;
  interval_seconds: number; last_observed_at: string | null; last_received_at: string | null;
  battery_mv: number | null; period_readings: number; diio: string | null; animal_name: string | null;
  assigned_from: string | null; historical_assignments: number;
};
export type OwnerGateway = ExportAsset & {
  gateway_eui: string | null; longitude: number | null; latitude: number | null;
  last_seen_at: string | null; node_id: number | null; period_receptions: number;
};
export type OwnerTelemetryDay = {
  day: string; hardware_id: string; name: string; samples: number; positions: number; temperatures: number;
  temperature_min: number | null; temperature_max: number | null; rest_samples: number; moving_samples: number;
  battery_min_mv: number | null; battery_max_mv: number | null; first_at: string; last_at: string;
};
export type OwnerTelemetryExport = OwnerExportContext & {
  summary: { readings: number; collars: number; days: number; first_at: string | null; last_at: string | null };
  daily: OwnerTelemetryDay[];
};
export type OwnerAlert = {
  id: string; opened_at: string; resolved_at: string | null; duration_minutes: number | null;
  type: string; severity: string; condition: string; attention: string;
  diio: string | null; animal_name: string | null; hardware_id: string; collar_name: string;
  geofence_name: string | null; geofence_version: number | null; latitude: number | null; longitude: number | null;
  position_observed_at: string | null; actions: number; action_log: string | null;
};
export type OwnerAlertsExport = OwnerExportContext & {
  summary: { alerts: number; active: number; resolved: number; critical: number; pending_attention: number };
  alerts: OwnerAlert[];
};
export type OwnerDevicesExport = OwnerExportContext & {
  summary: { collars: number; gateways: number; withdrawn_collars: number; withdrawn_gateways: number };
  collars: OwnerCollar[]; gateways: OwnerGateway[];
};
export type SupportKind = 'close_account' | 'change_email' | 'access_issue';
export type SupportStatus = 'pending' | 'resolved' | 'rejected';
export type SupportRequest = {
  id: string;
  kind: SupportKind;
  status: SupportStatus;
  description: string;
  response: string | null;
  created_at: string;
  resolved_at: string | null;
  read_at: string | null;
  requester_name: string;
  requester_email: string;
};
export const roleLabels: Record<string, string> = { admin: 'Administrador de plataforma', owner: 'Dueño', worker: 'Trabajador', veterinarian: 'Veterinario', operator: 'Trabajador', viewer: 'Solo lectura' };
export const changeLabels: Record<string, string> = { animal_profile: 'Ficha técnica', animal_status: 'Estado del bovino', animal_report: 'Reporte del bovino', health_record: 'Registro sanitario', battery_replacement: 'Cambio de batería', health_schedule: 'Agenda sanitaria' };
export const vitalLabels: Record<string, string> = { active: 'Activo', missing: 'Extraviado', dead: 'Muerto', slaughtered: 'Faenado', sold: 'Vendido', stolen: 'Robado', retired: 'Retirado' };
/** Estados que sacan al bovino del rebaño activo, nombrados como motivo de eliminación. */
export const removalReasons: Record<string, string> = { sold: 'Venta', dead: 'Muerte', stolen: 'Robo', slaughtered: 'Faena', retired: 'Otro retiro' };
export const changeStates: Record<string, string> = { pending: 'Pendiente de aprobación', approved: 'Aprobado', rejected: 'Rechazado', applied: 'Aplicado', direct: 'Aplicado directamente', trusted: 'Aplicado por confianza' };
export const healthLabels: Record<string, string> = { vaccine: 'Vacuna', vaccination: 'Vacuna', antibiotic: 'Antibiótico', treatment: 'Tratamiento', diagnosis: 'Diagnóstico', pathology: 'Patología', examination: 'Examen', observation: 'Observación', injury: 'Lesión', procedure: 'Procedimiento', other: 'Otro', death: 'Muerte', checkup: 'Control' };
export const operationLabels: Record<string, string> = { record: 'Registro', correct: 'Corrección', void: 'Anulación', plan: 'Planificada', replace: 'Reprogramada', cancel: 'Cancelada', complete: 'Completada' };

export type DeviceCandidateTransport = 'academic' | 'lorawan';
export type DeviceCandidateSource = 'usb' | 'radio';
export type DeviceCandidateStatus = 'pending' | 'approved' | 'dismissed';

export type DeviceCandidate = {
  id: string;
  hardware_id: string;
  transport: DeviceCandidateTransport;
  dev_eui: string | null;
  interval_seconds: number;
  firmware_version: string | null;
  source: DeviceCandidateSource;
  first_seen_at: string;
  last_seen_at: string;
  seen_count: number;
  last_payload: Record<string, unknown> | null;
  status: DeviceCandidateStatus;
  suggested_name: string;
};

export type DeviceCandidateApprove = {
  name: string;
  interval_seconds?: number;
  installed_at?: string;
  dev_eui?: string | null;
  enabled?: boolean;
};

export type DeviceCandidateApproveResult = {
  device: Device;
  candidate: DeviceCandidate;
};
