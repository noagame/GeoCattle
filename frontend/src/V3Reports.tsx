import { useState, type FormEvent } from 'react';
import { query, useData } from './api';
import { ReportDownloads } from './ReportDownloads';
import type { Animal, List } from './types';
import { dateInputValue, Empty, ErrorNotice, eventLabels, Loading, PageTitle, Panel, PanelTitle, PeriodFields, ScrollRegion, type DatePeriod } from './ui';
import { removalReasons } from './v3types';

const records = {
  inventario: 'Inventario actual',
  sanidad: 'Ficha sanitaria',
  agenda: 'Agenda sanitaria',
  mediciones: 'Mediciones',
  observaciones: 'Observaciones del rebaño',
  asignaciones: 'Asignaciones de collares',
  alertas: 'Alertas por bovino',
  actividad: 'Actividad diaria',
};
const indicators = {
  totales: 'Totales del predio',
  'serie-alertas': 'Alertas por período',
  'ranking-movimiento': 'Ranking de movimiento',
  'ranking-salidas': 'Ranking de salidas de geocerca',
};
const reports = { ...records, ...indicators };
const alertTypes = ['escape', 'communication_timeout', 'low_battery', 'high_surface_temperature', 'low_activity', 'proximity', 'config_timeout'];
type ReportKind = keyof typeof reports;
type Filters = { kind: ReportKind; animal_id: string; start: string; end: string; grain: string; alert_type: string };
type Report = { columns: string[]; items: string[][]; total: number; start: string | null; end: string | null; timezone: string };

function hasDates(kind: ReportKind) { return kind !== 'inventario' && kind !== 'totales'; }

// Los reportes se abren con los últimos 30 días: el día actual por sí solo suele no tener registros.
function lastDays(days: number, timeZone = 'America/Santiago'): DatePeriod {
  const end = dateInputValue(new Date(), timeZone);
  const first = new Date(`${end}T00:00:00Z`);
  first.setUTCDate(first.getUTCDate() - days + 1);
  return { preset: String(days), start: first.toISOString().slice(0, 10), end };
}

const isoDateTime = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?([+-]\d{2}:\d{2}|Z)?$/;
const isoDate = /^\d{4}-\d{2}-\d{2}$/;
const decimal = /^-?\d+\.\d+$/;

// Vista previa legible; Excel y CSV conservan los valores completos y los identificadores.
export function displayCell(value: string, timeZone: string) {
  if (!value) return '—';
  if (isoDateTime.test(value)) return new Intl.DateTimeFormat('es-CL', { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone }).format(new Date(value));
  if (isoDate.test(value)) { const [year, month, day] = value.split('-'); return `${day}-${month}-${year}`; }
  if (decimal.test(value)) return Number(value).toLocaleString('es-CL', { maximumFractionDigits: 2 });
  return value;
}

export function visibleColumns(columns: string[], items: string[][]) {
  return columns.map((column, index) => index).filter(index =>
    !/(^|\s)ID$/.test(columns[index]) && (columns[index] === 'Puesto' || items.some(row => row[index] !== '' && row[index] != null)));
}

function reportPath({ kind, animal_id, start, end, grain, alert_type }: Filters, format = '') {
  return `/v3/animal-reports/${kind}${query({
    animal_id: kind in indicators ? '' : animal_id,
    start: hasDates(kind) ? start : '', end: hasDates(kind) ? end : '', format,
    ...(kind === 'serie-alertas' ? { grain, alert_type } : {}),
  })}`;
}

export function AnimalReportsPage({ initialAnimal, canSeeIndicators }: { initialAnimal: string; canSeeIndicators: boolean }) {
  const [filters, setFilters] = useState<Filters>({
    kind: initialAnimal ? 'sanidad' : canSeeIndicators ? 'totales' : 'inventario',
    animal_id: initialAnimal, start: '', end: '', grain: 'day', alert_type: 'all',
  });
  const [applied, setApplied] = useState<Filters>(() => {
    const { start, end } = lastDays(30);
    return { ...filters, start, end };
  });
  const [period, setPeriod] = useState(() => lastDays(30));
  const [search, setSearch] = useState('');
  const chooseAnimal = !(filters.kind in indicators);
  const animals = useData<List<Animal>>(chooseAnimal ? `/animals${query({ limit: '100', q: search, registry: 'all' })}` : null);
  const result = useData<Report>(reportPath(applied));
  const data = result.data;
  const maxAlerts = applied.kind === 'serie-alertas' && data ? Math.max(1, ...data.items.map(row => Number(row[3]))) : 1;
  const shown = data ? visibleColumns(data.columns, data.items) : [];
  const hidden = data ? data.columns.length - shown.length : 0;
  const zone = data?.timezone ?? 'America/Santiago';

  function generate(event: FormEvent) {
    event.preventDefault();
    setApplied({ ...filters, start: period.start, end: period.end });
    result.reload();
  }

  return <>
    <PageTitle eyebrow="TRAZABILIDAD DEL PREDIO" title="Reportes del rebaño"
      description="Consulta y exporta los registros de un bovino o de todo el predio seleccionado." />
    <Panel>
      <form className="form-body" onSubmit={generate}>
        <div className="form-grid">
          <label>Tipo de reporte
            <select value={filters.kind} onChange={event => setFilters({ ...filters, kind: event.target.value as ReportKind })}>
              {canSeeIndicators && <optgroup label="Indicadores del predio">
                {Object.entries(indicators).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
              </optgroup>}
              <optgroup label="Registros del rebaño">
                {Object.entries(records).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
              </optgroup>
            </select>
          </label>
          {chooseAnimal && <><label>Buscar por DIIO o nombre
            <input type="search" maxLength={100} value={search} onChange={event => setSearch(event.target.value)} />
          </label>
          <label>Bovino
            <select value={filters.animal_id} onChange={event => setFilters({ ...filters, animal_id: event.target.value })}>
              <option value="">Todos los bovinos</option>
              {filters.animal_id && !animals.data?.items.some(animal => animal.id === filters.animal_id) &&
                <option value={filters.animal_id}>Bovino seleccionado</option>}
              {animals.data?.items.map(animal => <option key={animal.id} value={animal.id}>{animal.diio} · {animal.name}{animal.vital_status in removalReasons && ' (eliminado)'}</option>)}
            </select>
          </label></>}
          {hasDates(filters.kind) && <PeriodFields value={period} onChange={setPeriod}
            timeZone={zone} defaultLabel="Día actual del predio" />}
          {filters.kind === 'serie-alertas' && <>
            <label>Agrupar por<select value={filters.grain} onChange={event => setFilters({ ...filters, grain: event.target.value })}>
              <option value="day">Día</option><option value="week">Semana</option><option value="month">Mes</option>
            </select></label>
            <label>Tipo de alerta<select value={filters.alert_type} onChange={event => setFilters({ ...filters, alert_type: event.target.value })}>
              <option value="all">Todas las alertas</option>
              {alertTypes.map(type => <option key={type} value={type}>{eventLabels[type]}</option>)}
            </select></label>
          </>}
        </div>
        <ErrorNotice error={animals.error} retry={animals.reload} />
        <div className="form-actions"><button className="button primary" disabled={result.loading}>Generar reporte</button></div>
      </form>
    </Panel>
    <Panel>
      <PanelTitle title={reports[applied.kind]}
        subtitle={data && data.start && data.end ? `${displayCell(data.start, zone)} a ${displayCell(data.end, zone)} · ${data.timezone}` : undefined}
        action={<ReportDownloads key={reportPath(applied)} disabled={result.loading || !!result.error || !data?.total}
          path={format => reportPath({ ...applied, start: data?.start ?? '', end: data?.end ?? '' }, format)} />} />
      <ErrorNotice error={result.error} retry={result.reload} />
      {applied.kind === 'ranking-movimiento' && <p className="form-intro">Solo incluye bovinos con collar asignado en el período. El porcentaje usa las muestras clasificadas como movimiento o reposo. Para obtener un puesto se requieren 10 muestras clasificadas y datos en al menos la mitad de los días con collar asignado.</p>}
      {applied.kind === 'ranking-salidas' && <p className="form-intro">Solo incluye bovinos con collar asignado en el período. Cada alerta de salida se cuenta una vez, al abrirse. Para obtener un puesto se requiere al menos una alerta y 10 posiciones válidas durante una asignación de pastoreo en al menos la mitad de los días con collar asignado.</p>}
      {applied.kind === 'serie-alertas' && <p className="form-intro">Del intervalo más reciente al más antiguo. Las alertas se cuentan por fecha de apertura. Los días con lecturas asignadas indican cuánta observación hubo durante cada intervalo.</p>}
      {applied.kind === 'agenda' && <p className="form-intro">Incluye las atenciones del período y también las pendientes programadas después, primero la más próxima.</p>}
      {result.loading ? <Loading /> : data?.total ? <>
        <div className="list-toolbar">
          <span className="list-count">{data.total} {data.total === 1 ? 'fila' : 'filas'} · Vista previa de {data.items.length}{hidden ? ` · ${hidden} columnas internas o vacías solo en la descarga` : ''}</span>
        </div>
        <ScrollRegion label={`Vista previa · ${reports[applied.kind]}`}>
          <table>
            <thead><tr>{shown.map(column => <th scope="col" key={data.columns[column]}>{data.columns[column]}</th>)}</tr></thead>
            <tbody>{data.items.map((row, index) => <tr key={index}>
              {shown.map(column => <td key={data.columns[column]}>{
                applied.kind === 'serie-alertas' && column === 3 ? <>
                    <meter min={0} max={maxAlerts} value={Number(row[column])} aria-label="Alertas del intervalo" />{' '}{row[column]}
                  </> : displayCell(row[column], zone)
              }</td>)}
            </tr>)}</tbody>
          </table>
        </ScrollRegion>
      </> : !result.error && <Empty title="Sin registros para estos filtros" description="Selecciona otro día, período o bovino." />}
    </Panel>
  </>;
}
