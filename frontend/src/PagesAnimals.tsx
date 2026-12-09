import { useState, type FormEvent } from 'react';
import { Activity, ArrowRight, Battery, ChevronLeft, ChevronRight, MapPin, Pencil, Plus, Search, Thermometer, Trash2, Wifi } from 'lucide-react';
import type { Animal, AssociationHistory, Geofence, List, Sector, Telemetry } from './types';
import { age, date, message, query, useData, write } from './api';
import { Badge, Detail, Empty, ErrorNotice, Loading, Modal, PageTitle, Panel, PanelTitle, SectionTabs, Submit } from './ui';
import { CattleMap } from './Map';
import { movement, battery, TelemetryDetails } from './TelemetryView';
import { ReportDownloads } from './ReportDownloads';
import { CollarLifecycleDialog, type CollarAction } from './CollarLifecycle';
import type { Notify } from './App';
import { removalReasons } from './v3types';

export function AnimalForm({ animal, onClose, onSaved }: { animal?: Animal; onClose: () => void; onSaved: () => void }) {
  const sectors = useData<List<Sector>>('/sectors');
  const [diio, setDiio] = useState(animal?.diio ?? '');
  const [name, setName] = useState(animal?.name ?? '');
  const [orientation, setOrientation] = useState(animal?.orientation ?? 'meat');
  const [sector, setSector] = useState(animal?.sector_id ?? '');
  const [enabled, setEnabled] = useState(animal?.enabled ?? true);
  const [error, setError] = useState(''); const [busy, setBusy] = useState(false);
  async function submit(event: FormEvent) {
    event.preventDefault(); setBusy(true); setError('');
    try {
      await write(`/animals${animal ? `/${animal.id}` : ''}`, animal ? { name, orientation, sector_id: sector || null, enabled } : { diio, name, orientation, ...(sector ? { sector_id: sector } : {}) }, animal ? 'PATCH' : 'POST');
      onSaved();
    } catch (err) { setError(err instanceof Error ? err.message : 'No se pudo guardar el animal.'); }
    finally { setBusy(false); }
  }
  return <Modal title={animal ? 'Editar animal' : 'Registrar animal'} onClose={onClose}><form onSubmit={submit} className="form-body"><p className="form-intro">El DIIO identifica al animal. El collar se asocia por separado y conserva su historial.</p><label>DIIO<input value={diio} onChange={e => setDiio(e.target.value)} required disabled={!!animal} maxLength={100} placeholder="Identificación oficial" /><small>Se conservan los ceros iniciales. {animal && 'La identificación original es inmutable.'}</small></label><label>Nombre<input value={name} onChange={e => setName(e.target.value)} required maxLength={120} placeholder="Nombre del animal" /></label><div className="form-grid"><label>Orientación<select value={orientation} onChange={e => setOrientation(e.target.value as 'meat' | 'milk')}><option value="meat">Carne</option><option value="milk">Leche</option></select></label><label>Sector<select value={sector} onChange={e => setSector(e.target.value)} disabled={sectors.loading || !!animal?.pasture_assignment}><option value="">Sin sector</option>{sectors.data?.items.filter(s => s.active !== false || s.id === sector).map(s => <option key={s.id} value={s.id}>{s.name}</option>)}</select>{animal?.pasture_assignment && <small>El sector sigue la zona de pastoreo asignada. Cámbiala desde la ficha para conservar su historial.</small>}</label></div>{animal && <label className="checkbox-field"><input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} /><span>Animal habilitado para supervisión</span></label>}<ErrorNotice error={sectors.error} retry={sectors.reload} /><ErrorNotice error={error} /><div className="form-actions"><button type="button" className="button secondary" onClick={onClose} disabled={busy}>Cancelar</button><Submit busy={busy}>{animal ? 'Guardar cambios' : 'Registrar animal'}</Submit></div></form></Modal>;
}
const removalDay = new Intl.DateTimeFormat('es-CL', { dateStyle: 'medium', timeZone: 'America/Santiago' });
const removalDate = (animal: Animal) => animal.removed_at ? removalDay.format(new Date(animal.removed_at)) : 'Sin registrar';
function AnimalRegistryDialog({ animal, onClose, onSaved }: { animal: Animal; onClose: () => void; onSaved: (notice: string) => void }) {
  const removed = animal.vital_status in removalReasons;
  const [reason, setReason] = useState(''); const [busy, setBusy] = useState(false); const [error, setError] = useState('');
  const [idempotency] = useState(() => crypto.randomUUID());
  async function submit(event: FormEvent) {
    event.preventDefault(); setBusy(true); setError('');
    try {
      await write('/v3/changes', { action: 'animal_status', animal_id: animal.id, expected_version: animal.version, payload: { status: removed ? 'active' : reason }, idempotency_key: idempotency });
      onSaved(removed ? 'Animal restaurado entre los activos.' : 'Animal eliminado de los activos. Su historial se conserva en Eliminados.');
    } catch (err) { setError(message(err)); setBusy(false); }
  }
  return <Modal title={removed ? 'Restaurar animal' : 'Eliminar animal'} onClose={() => { if (!busy) onClose(); }}><form className="form-body" onSubmit={submit} aria-busy={busy}>
    <p><strong>{animal.name} · DIIO {animal.diio}</strong>. {removed
      ? 'Volverá a los animales activos. El collar y la zona de pastoreo se asignan de nuevo por separado.'
      : 'Saldrá de los animales activos y quedará en Eliminados con su motivo e historial. Se liberan su collar y su zona de pastoreo y se resuelven sus alertas activas.'}</p>
    {!removed && <label>Motivo de eliminación<select required value={reason} onChange={e => setReason(e.target.value)}><option value="">Selecciona el motivo</option>{Object.entries(removalReasons).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>}
    <ErrorNotice error={error} />
    <div className="form-actions"><button type="button" className="button secondary" onClick={onClose} disabled={busy}>Cancelar</button>{removed ? <Submit busy={busy}>Restaurar animal</Submit>
      : <button type="submit" className="button collar-danger-submit" disabled={busy}><Trash2 size={17} aria-hidden="true" />{busy ? 'Eliminando…' : 'Eliminar animal'}</button>}</div>
  </form></Modal>;
}
export function AnimalsPage({ search, setSearch, canWrite, notify, onChanged }: { search: string; setSearch: (value: string) => void; canWrite: boolean; notify: Notify; onChanged: () => void }) {
  const [sector, setSector] = useState(''); const [offset, setOffset] = useState(0);
  const [registry, setRegistry] = useState<'active' | 'removed'>('active'); const removed = registry === 'removed';
  const sectors = useData<List<Sector>>('/sectors');
  const animals = useData<List<Animal>>(`/animals${query({ q: search, sector_id: sector, registry, limit: '100', offset: String(offset) })}`);
  const [adding, setAdding] = useState(false); const [selected, setSelected] = useState<string | null>(null);
  const list = <Panel><div className="list-toolbar"><label className="search-field"><Search size={17} /><input aria-label="Buscar por nombre o DIIO" placeholder="Buscar por nombre o DIIO…" value={search} onChange={e => { setSearch(e.target.value); setOffset(0); }} /></label><select aria-label="Filtrar animales por sector" value={sector} onChange={e => { setSector(e.target.value); setOffset(0); }}><option value="">Todos los sectores</option>{sectors.data?.items.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}</select><span className="list-count">{animals.data?.total ?? '—'} animales</span></div><ErrorNotice error={animals.error} retry={animals.reload} /><ErrorNotice error={sectors.error} retry={sectors.reload} />{animals.loading && <Loading />}{!animals.loading && animals.data && (animals.data.items.length ? <><div className="table-scroll"><table className="card-table"><thead><tr><th>Animal / DIIO</th><th>Orientación</th><th>Sector</th>{removed ? <><th>Motivo de eliminación</th><th>Fecha de eliminación</th></> : <><th>Estado</th><th>Posición</th><th>Collar</th><th>Eventos</th></>}<th aria-label="Ver animal" /></tr></thead><tbody>{animals.data.items.map(animal => <tr key={animal.id}><td><div className="animal-cell"><span className={`animal-avatar ${animal.status}`}><MapPin size={18} /></span><div><button className="row-title" onClick={() => setSelected(animal.id)}>{animal.name || 'Sin nombre'}</button><small>{animal.diio}{!removed && !animal.enabled && ' · Deshabilitado'}</small></div></div></td><td data-label="Orientación">{animal.orientation === 'meat' ? 'Carne' : 'Leche'}</td><td data-label="Sector">{animal.sector_name ?? 'Sin sector'}</td>{removed ? <><td data-label="Motivo de eliminación">{removalReasons[animal.vital_status]}</td><td data-label="Fecha de eliminación">{removalDate(animal)}</td></> : <><td data-label="Estado"><Badge status={animal.status} /></td><td data-label="Posición">{age(animal.position_age_seconds)}<small>{animal.position_status === 'fresh' ? 'Vigente' : animal.position_status === 'stale' ? 'Vencida' : 'Sin posición conocida'}</small></td><td data-label="Collar">{animal.device_name ?? 'Sin collar'}</td><td data-label="Eventos activos"><span className={`event-count ${animal.active_events ? 'has-events' : ''}`}>{animal.active_events}</span></td></>}<td className="card-table-action"><button className="icon-button" onClick={() => setSelected(animal.id)} aria-label={`Abrir ficha de ${animal.name || animal.diio}`}><ArrowRight size={17} /></button></td></tr>)}</tbody></table></div><Pagination offset={offset} count={animals.data.items.length} total={animals.data.total} limit={100} onChange={setOffset} /></> : <Empty title={search || sector ? 'No encontramos animales con ese filtro' : removed ? 'Sin animales eliminados' : 'Registra el primer animal'} description={search || sector ? 'Prueba otro nombre, DIIO o sector.' : removed ? 'Los animales vendidos, muertos o robados quedarán aquí con su motivo.' : 'El rebaño y su información aparecerán aquí.'} />)}</Panel>;
  return <><PageTitle eyebrow="GESTIÓN DEL REBAÑO" title="Mis animales" description="Identificación, ubicación y seguimiento individual." actions={canWrite && <button className="button primary" onClick={() => setAdding(true)}><Plus size={17} />Registrar animal</button>} /><SectionTabs label="Registro de animales" active={registry} onChange={id => { setRegistry(id); setOffset(0); }} sections={[
    { id: 'active', label: 'Activos', content: !removed && list },
    { id: 'removed', label: 'Eliminados', content: removed && list },
  ]} />{adding && <AnimalForm onClose={() => setAdding(false)} onSaved={() => { setAdding(false); animals.reload(); notify('Animal registrado correctamente.'); }} />}{selected && <AnimalDetail animalId={selected} onClose={() => setSelected(null)} canWrite={canWrite} notify={notify} onChanged={() => { animals.reload(); onChanged(); }} />}</>;
}
function localInput(dateValue: Date) { const local = new Date(dateValue.getTime() - dateValue.getTimezoneOffset() * 60000); return local.toISOString().slice(0, 16); }
export function AnimalDetail({ animalId, onClose, canWrite, notify, onChanged }: { animalId: string; onClose: () => void; canWrite: boolean; notify: Notify; onChanged: () => void }) {
  const animal = useData<Animal>(`/animals/${animalId}`);
  const fences = useData<List<Geofence>>('/geofences');
  const sectors = useData<List<Sector>>('/sectors');
  const [editing, setEditing] = useState(false); const [zone, setZone] = useState('');
  const [zoneError, setZoneError] = useState(''); const [zoneBusy, setZoneBusy] = useState(false);
  const [from, setFrom] = useState(() => localInput(new Date(Date.now() - 86400000)));
  const [to, setTo] = useState(() => localInput(new Date()));
  const [range, setRange] = useState(() => ({ from: new Date(Date.now() - 86400000).toISOString(), to: new Date().toISOString() }));
  const [rangePreset, setRangePreset] = useState('1');
  const [rangeError, setRangeError] = useState(''); const [offset, setOffset] = useState(0);
  const [assignmentOffset, setAssignmentOffset] = useState(0);
  const associations = useData<List<AssociationHistory>>(`/animals/${animalId}/assignments?limit=50&offset=${assignmentOffset}`);
  const history = useData<List<Telemetry>>(`/animals/${animalId}/history${query({ from: '', start: range.from, end: range.to, limit: '100', offset: String(offset) })}`);
  const info = animal.data;
  const removed = !!info && info.vital_status in removalReasons; const [changingRegistry, setChangingRegistry] = useState(false);
  const collarAssignmentId = info?.collar_assignment?.id;
  const [lifecycle, setLifecycle] = useState<CollarAction | null>(null);
  function refreshCollar() {
    setLifecycle(null);
    animal.reload(); associations.reload(); history.reload(); onChanged();
  }
  function applyRange(event?: FormEvent) {
    event?.preventDefault();
    const a = new Date(from); const b = new Date(to);
    if (!Number.isFinite(a.getTime()) || !Number.isFinite(b.getTime()) || a >= b) { setRangeError('El inicio debe ser anterior al término del período.'); return; }
    setRangeError(''); setOffset(0); setRange({ from: a.toISOString(), to: b.toISOString() });
  }
  function quickRange(days: number) {
    const end = new Date(); const start = new Date(Date.now() - days * 86400000);
    setFrom(localInput(start)); setTo(localInput(end)); setRange({ from: start.toISOString(), to: end.toISOString() }); setOffset(0); setRangeError('');
  }
  async function assignZone(event: FormEvent) {
    event.preventDefault(); setZoneBusy(true); setZoneError('');
    try { await write('/pasture-assignments', { animal_id: animalId, geofence_id: zone }); animal.reload(); associations.reload(); onChanged(); notify('Zona asignada. Se conserva la vigencia anterior.'); }
    catch (err) { setZoneError(err instanceof Error ? err.message : 'No se pudo asignar la zona.'); }
    finally { setZoneBusy(false); }
  }
  if (editing && info) return <AnimalForm animal={info} onClose={() => setEditing(false)} onSaved={() => { setEditing(false); animal.reload(); onChanged(); notify('Animal actualizado correctamente.'); }} />;
  return <><Modal title={info ? `${info.name} · DIIO ${info.diio}` : 'Ficha del animal'} onClose={onClose} wide><div className="animal-detail"><ErrorNotice error={animal.error} retry={animal.reload} />{!info && animal.loading ? <Loading /> : info && <><div className="detail-head"><div className="detail-badges">{removed ? <Badge status="unknown">Eliminado</Badge> : <Badge status={info.status} />}<span className="neutral-tag">{info.orientation === 'meat' ? 'Carne' : 'Leche'}</span>{info.last_telemetry?.source === 'sim' && <span className="simulation-tag">ORIGEN SIMULADO</span>}</div>{canWrite && <div className="row-actions">{removed ? <button className="button secondary small" onClick={() => setChangingRegistry(true)}>Restaurar animal</button> : <><button className="button secondary small" onClick={() => setEditing(true)}><Pencil size={15} />Editar animal</button><button className="button secondary small" onClick={() => setChangingRegistry(true)}><Trash2 size={15} />Eliminar animal</button></>}</div>}</div><dl className="details-grid">{removed && <><Detail label="Motivo de eliminación" value={removalReasons[info.vital_status]} /><Detail label="Fecha de eliminación" value={removalDate(info)} /></>}<Detail label="Sector" value={info.sector_name ?? 'Sin sector'} /><Detail label="Zona de pastoreo asignada" value={info.pasture_assignment ? <>{info.pasture_assignment.geofence_name} · v{info.pasture_assignment.geofence_version}<small>{info.pasture_assignment.sector_name} · desde {date(info.pasture_assignment.valid_from)}</small></> : 'Sin geocerca asignada'} /><Detail label="Dispositivo asociado" value={info.device_name ?? 'Sin dispositivo'} /><Detail label="Última posición" value={<>{age(info.position_age_seconds)}<small>{info.position_status === 'fresh' ? 'Vigente' : info.position_status === 'stale' ? 'Vencida' : 'Desconocida'}</small></>} /><Detail label="Geocerca" value={info.geofence_status === 'inside' ? 'Dentro de la zona' : info.geofence_status === 'outside' ? 'Fuera de la zona' : info.geofence_status === 'pending' ? 'Evaluación pendiente' : 'Sin información'} /></dl><div className="sensor-grid"><div><Thermometer size={19} /><span>Temperatura superficial<strong>{info.last_telemetry?.surface_temperature_c == null ? 'Sin lectura' : `${info.last_telemetry.surface_temperature_c.toFixed(1)} °C`}</strong></span></div><div><Activity size={19} /><span>Movimiento<strong>{info.last_telemetry ? movement(info.last_telemetry) : 'Sin lectura'}</strong></span></div><div><Battery size={19} /><span>Batería estimada<strong>{info.last_telemetry ? battery(info.last_telemetry) : 'Sin lectura'}</strong></span></div><div><Wifi size={19} /><span>Comunicación<strong>{info.communication_status === 'recent' ? 'Reciente' : info.communication_status === 'absent' ? 'Ausente' : 'Desconocida'}</strong></span></div></div><p className="sensor-caption">Sensores de la lectura: {date(info.last_telemetry?.observed_at)} · Origen: {info.last_telemetry?.source === 'sim' ? 'simulado' : info.last_telemetry?.source === 'academic' ? 'académico' : info.last_telemetry?.source === 'lorawan' ? 'LoRaWAN' : 'sin lectura'}. La temperatura superficial y la actividad requieren contexto; no representan diagnóstico clínico.</p>{info.last_telemetry && <details className="telemetry-json"><summary>Todos los sensores de la última lectura</summary><TelemetryDetails sample={info.last_telemetry} /></details>}{canWrite && !removed && <form onSubmit={assignZone} className="inline-assignment"><label>Asignar zona de pastoreo<select required value={zone} onChange={e => setZone(e.target.value)}><option value="">Selecciona una geocerca activa</option>{fences.data?.items.filter(f => f.active).map(f => <option key={f.id} value={f.id}>{sectors.data?.items.filter(s => f.sector_ids.includes(s.id)).map(s => s.name).join(' / ') || 'Sector'} · {f.name} · v{f.version}{f.id === info.pasture_assignment?.geofence_id ? ' · actual' : ''}</option>)}</select></label><button className="button secondary" disabled={zoneBusy || !zone || zone === info.pasture_assignment?.geofence_id}>{zoneBusy ? 'Asignando…' : 'Asignar zona'}</button></form>}<ErrorNotice error={zoneError || fences.error} retry={fences.error ? fences.reload : undefined} /><section className="history-section"><PanelTitle title="Asociaciones de collar y pastoreo" subtitle="Vigencias históricas: las nuevas asignaciones no reescriben las lecturas anteriores."
    action={canWrite && collarAssignmentId && <button className="button secondary small" onClick={() => setLifecycle({ kind: 'close', id: collarAssignmentId, name: info.device_name ?? 'Collar asociado' })}>Desvincular del bovino</button>} /><ErrorNotice error={associations.error} retry={associations.reload} />{!associations.data && !associations.error && <Loading label="Consultando asociaciones…" />}{associations.data && (associations.data.items.length ? <><div className="table-scroll"><table><thead><tr><th>Tipo</th><th>Collar / zona</th><th>Sector</th><th>Vigencia</th><th>Estado</th><th>Responsable</th></tr></thead><tbody>{associations.data.items.map(a => <tr key={`${a.kind}-${a.id}`}><td>{a.kind === 'collar' ? 'Collar' : 'Pastoreo'}</td><td>{a.kind === 'collar' ? a.device_name ?? a.hardware_id : `${a.geofence_name} · v${a.geofence_version}`}{a.hardware_id && <small>{a.hardware_id}</small>}</td><td>{a.sector_name ?? '—'}</td><td>{date(a.valid_from)}<small>{a.valid_to ? `Hasta ${date(a.valid_to)}` : 'Sin término'}</small></td><td><Badge status={a.active ? 'normal' : 'unknown'}>{a.active ? 'Vigente' : 'Histórica'}</Badge></td><td>{a.assigned_by_name ?? 'No registrado'}</td></tr>)}</tbody></table></div><Pagination offset={assignmentOffset} limit={50} count={associations.data.items.length} total={associations.data.total} onChange={setAssignmentOffset} /></> : <Empty title="Sin asociaciones registradas" />)}</section><section className="history-section"><PanelTitle title="Historial y trayectoria" subtitle="Posiciones y sensores del período seleccionado" action={<ReportDownloads key={JSON.stringify([animalId, range])} disabled={!!history.error || !history.data?.total}
    path={format => `/reports/telemetry.${format}${query({ animal_id: animalId, start: range.from, end: range.to })}`} />} /><form onSubmit={applyRange} className="range-form">
      <label>Período<select value={rangePreset} onChange={event => {
        const preset = event.target.value;
        setRangePreset(preset);
        if (preset !== 'custom') quickRange(Number(preset));
      }}><option value="1">Últimas 24 h</option><option value="7">Últimos 7 días</option><option value="30">Últimos 30 días</option><option value="custom">Rango personalizado</option></select></label>
      {rangePreset === 'custom' && <><label>Desde<input type="datetime-local" required value={from} onChange={e => setFrom(e.target.value)} /></label><label>Hasta<input type="datetime-local" required value={to} onChange={e => setTo(e.target.value)} /></label><button className="button secondary" type="submit">Consultar</button></>}</form><ErrorNotice error={rangeError || history.error} retry={history.error ? history.reload : undefined} />{history.loading && <Loading label="Consultando historial…" />}<CattleMap animals={[info]} geofences={fences.data?.items.filter(f => f.id === info.pasture_assignment?.geofence_id) ?? []} history={history.data?.items ?? []} height="small" /><p className="sensor-caption">Trayectoria de la página actual; Excel y CSV exportan todo el rango aplicado (hasta 50.000 lecturas). Las lecturas sin fix interrumpen el trazado. Los rangos se interpretan en la zona horaria de este equipo; las horas visibles corresponden a Chile.</p>{!history.loading && history.data && (history.data.items.length ? <><div className="table-scroll history-table"><table><thead><tr><th>Hora observada / recibida</th><th>Posición GNSS</th><th>Temp. superficial</th><th>Actividad</th><th>Batería</th><th>Origen</th></tr></thead><tbody>{history.data.items.map(t => <tr key={t.id}><td>{date(t.observed_at)}<small>Recibida {date(t.received_at)}</small></td><td>{t.gnss_valid && t.latitude != null && t.longitude != null ? `${t.latitude.toFixed(5)}, ${t.longitude.toFixed(5)}` : 'Sin fix válido'}</td><td>{t.surface_temperature_c == null ? 'Sin lectura' : `${t.surface_temperature_c.toFixed(1)} °C`}</td><td>{t.activity_index ?? 'Sin lectura'}</td><td>{t.battery_mv == null ? 'Sin lectura' : `${t.battery_mv} mV`}</td><td>{t.source === 'sim' ? <span className="simulation-tag">SIM</span> : t.source === 'academic' ? 'Académico' : 'LoRaWAN'}<small>Sec. {t.seq}</small></td></tr>)}</tbody></table></div><Pagination offset={offset} limit={100} count={history.data.items.length} total={history.data.total} onChange={setOffset} /></> : <Empty title="No hay lecturas en este período" description="Selecciona otro rango. El historial estará disponible a medida que se reciban datos." />)}</section></>}</div></Modal>
    {canWrite && changingRegistry && info && <AnimalRegistryDialog animal={info} onClose={() => setChangingRegistry(false)}
      onSaved={notice => { onChanged(); notify(notice); onClose(); }} />}
    {canWrite && lifecycle && <CollarLifecycleDialog action={lifecycle} onCancel={() => setLifecycle(null)}
      onSaved={notice => { refreshCollar(); notify(notice); }} onRefresh={refreshCollar} />}
  </>;
}
export function Pagination({ offset, count, total, limit, onChange }: { offset: number; count: number; total: number; limit: number; onChange: (offset: number) => void }) {
  return <div className="pagination"><span>{total ? `${offset + 1}–${offset + count} de ${total}` : '0 registros'}</span><div><button className="icon-button" aria-label="Página anterior" disabled={offset === 0} onClick={() => onChange(Math.max(0, offset - limit))}><ChevronLeft size={18} /></button><button className="icon-button" aria-label="Página siguiente" disabled={offset + count >= total} onClick={() => onChange(offset + limit)}><ChevronRight size={18} /></button></div></div>;
}
