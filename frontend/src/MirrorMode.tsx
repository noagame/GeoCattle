import { createContext, useContext, useState } from 'react';
import { Info, Radio, WifiOff } from 'lucide-react';
import { date, formatApiDetail, useData } from './api';
import { Pagination } from './PagesAnimals';
import { Badge, Empty, ErrorNotice, Loading, PageTitle, Panel, PanelTitle } from './ui';
import type { List, User } from './types';
import type { MirrorConnection, MirrorInfo, MirrorSubmission } from './v3types';
import { canWrite, durationText, fieldDateTime, fieldOnlyMessage, freshnessText, mirrorPollInterval, submissionLabels, type WriteFeature } from './mirror';

export const MirrorContext = createContext<{ info?: MirrorInfo; role?: User['role'] }>({});

export function useMirrorInfo(userId?: string) {
  // El pulso describe la instalación y se conserva al seleccionar otro predio.
  return useData<MirrorInfo>(userId ? '/mirror/info' : null, mirrorPollInterval, userId);
}

export function useMirror() {
  const { info, role } = useContext(MirrorContext);
  return { replica: info?.mode === 'replica', canWrite: (feature: WriteFeature) => canWrite(info?.mode, role, feature) };
}

export function MirrorBanner({ info }: { info: MirrorInfo }) {
  if (info.mode !== 'replica') return null;
  const online = info.field_online && !!info.heartbeat_at;
  const Icon = online ? Radio : WifiOff;
  return <div className={`mirror-banner${online ? '' : ' mirror-banner-offline'}`}>
    <Icon size={17} aria-hidden="true" /><span>{freshnessText(info)}</span>
  </div>;
}

export function FieldOnlyNotice({ message = fieldOnlyMessage }: { message?: string }) {
  return <div className="notice"><Info size={17} aria-hidden="true" /><span>{message}</span></div>;
}

const submissionKinds: Record<MirrorSubmission['kind'], string> = {
  admin_order: 'Orden de administración', remote_change: 'Solicitud de cambio', draft_revision: 'Borrador',
  support_request: 'Solicitud de soporte',
};

export function MirrorSubmissions({ user, onOpenDrafts }: { user: User; onOpenDrafts: (farmId: string) => void }) {
  const [offset, setOffset] = useState(0);
  const limit = 25;
  const submissions = useData<List<MirrorSubmission>>(`/mirror/submissions?limit=${limit}&offset=${offset}`, mirrorPollInterval);
  return <>
    <PageTitle title="Mis envíos" description="Consulta el estado de tus solicitudes y órdenes al PC del campo." />
    <Panel>
      <ErrorNotice error={submissions.error} retry={submissions.reload} />
      {submissions.loading && !submissions.data ? <Loading /> : submissions.data?.items.length ? <div className="v3-changes">
        {submissions.data.items.map(item => {
          const reason = item.result?.reason || formatApiDetail(item.result?.detail);
          const farmId = item.farm_id;
          const farm = user.farms?.find(farm => farm.id === farmId);
          const canOpenDrafts = farmId && (user.farm_id === farmId || farm);
          return <article key={item.outbox_id}>
            <div className="v3-change-header mirror-item-heading">
              <div><strong>{submissionKinds[item.kind]}</strong><small>{date(item.created_at)}{farm && ` · ${farm.name}`}</small></div>
              <Badge status={item.status === 'applied' ? 'normal' : ['failed', 'rejected'].includes(item.status) ? 'critical' : 'warning'}>
                {submissionLabels[item.status]}
              </Badge>
            </div>
            {reason && <p className="form-intro">{reason}</p>}
            {item.status === 'conflict' && canOpenDrafts && <button className="text-button" onClick={() => onOpenDrafts(farmId)}>Ver mis borradores</button>}
          </article>;
        })}
      </div> : !submissions.error && <Empty title="Todavía no tienes envíos" />}
      {submissions.data && (offset > 0 || submissions.data.total > limit) &&
        <Pagination offset={offset} limit={limit} count={submissions.data.items.length} total={submissions.data.total} onChange={setOffset} />}
    </Panel>
  </>;
}

export function MirrorConnections() {
  const [offset, setOffset] = useState(0);
  const limit = 25;
  const connections = useData<List<MirrorConnection> & { first_received_at: string | null }>(
    `/mirror/connections?limit=${limit}&offset=${offset}`, mirrorPollInterval);
  const data = connections.data;
  return <>
    <PageTitle eyebrow="GOBERNANZA DE PLATAFORMA" title="Conexión del campo"
      description="Cuándo transmitió el PC del campo a este servidor y cuándo se desconectó." />
    <Panel>
      <PanelTitle title="Historial de conexión" subtitle={data?.first_received_at
        ? `Primer registro recibido: ${fieldDateTime(data.first_received_at)} · hora de Chile` : 'Hora de Chile'} />
      <ErrorNotice error={connections.error} retry={connections.reload} />
      {connections.loading && !data ? <Loading label="Cargando el historial de conexión…" /> : data?.items.length ? <div className="table-scroll">
        <table className="card-table" aria-label="Historial de conexión del campo">
          <thead><tr>
            <th scope="col">Estado</th><th scope="col">Primer registro</th><th scope="col">Tiempo transmitiendo</th>
            <th scope="col">Desconectado desde</th><th scope="col">Tiempo desconectado</th><th scope="col">Reconexión</th>
          </tr></thead>
          <tbody>{data.items.map(item => <tr key={item.started_at}>
            <td><Badge status={item.online ? 'normal' : item.reconnected_at ? 'unknown' : 'critical'}>
              {item.online ? 'Transmitiendo' : item.reconnected_at ? 'Finalizado' : 'Desconectado'}
            </Badge></td>
            <td data-label="Primer registro">{fieldDateTime(item.started_at)}</td>
            <td data-label="Tiempo transmitiendo">{durationText(item.connected_seconds)}</td>
            <td data-label="Desconectado desde">{item.disconnected_at ? fieldDateTime(item.disconnected_at) : '—'}</td>
            <td data-label="Tiempo desconectado">{item.disconnected_seconds == null ? '—' : durationText(item.disconnected_seconds)}</td>
            <td data-label="Reconexión">{item.reconnected_at ? fieldDateTime(item.reconnected_at) : '—'}</td>
          </tr>)}</tbody>
        </table>
      </div> : !connections.error && <Empty title="Todavía no se reciben registros del campo" />}
      {data && (offset > 0 || data.total > limit) &&
        <Pagination offset={offset} limit={limit} count={data.items.length} total={data.total} onChange={setOffset} />}
    </Panel>
  </>;
}
