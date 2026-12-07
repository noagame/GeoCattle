import { Fragment, useId, useState, type ReactNode } from 'react';
import { ChevronLeft, ChevronRight } from 'lucide-react';
import { dateInputValue } from './ui';
import { monthWeeks, shiftMonth } from './calendarMonth';
import { healthLabels, type Schedule } from './v3types';

const timeZone = 'America/Santiago';
const weekdays = ['lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo'];
// Los días ya están en hora de Chile: se formatean en UTC para no desplazarlos.
const monthTitle = new Intl.DateTimeFormat('es-CL', { month: 'long', year: 'numeric', timeZone: 'UTC' });
const dayTitle = new Intl.DateTimeFormat('es-CL', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' });
const time = new Intl.DateTimeFormat('es-CL', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone });
const kindLabel = (kind: string) => healthLabels[kind] ?? (kind === 'checkup' ? 'Control' : kind);
const countLabel = (count: number) => count === 1 ? '1 atención' : `${count} atenciones`;

export function HealthCalendar({ schedules, actions }: { schedules: Schedule[]; actions?: (schedule: Schedule) => ReactNode }) {
  const detailId = useId();
  const today = dateInputValue(new Date(), timeZone);
  const byDay = new Map<string, Schedule[]>();
  for (const schedule of [...schedules].sort((a, b) => Date.parse(a.due_at) - Date.parse(b.due_at))) {
    const day = dateInputValue(new Date(schedule.due_at), timeZone);
    byDay.set(day, [...(byDay.get(day) ?? []), schedule]);
  }
  const days = [...byDay.keys()];
  const overdue = days.filter(day => day < today);
  // Abre en la próxima atención y, si todas vencieron, en la más reciente.
  const [selected, setSelected] = useState<string | null>(() => days.find(day => day >= today) ?? days.at(-1) ?? null);
  const [month, setMonth] = useState(() => (selected ?? today).slice(0, 7));
  function show(day: string) { setMonth(day.slice(0, 7)); setSelected(day); }
  function changeMonth(offset: number) { setMonth(shiftMonth(month, offset)); setSelected(null); }

  return <div className="health-calendar">
    <div className="health-calendar-toolbar">
      <h3 aria-live="polite">{monthTitle.format(new Date(`${month}-01`))}</h3>
      <div>
        <button type="button" className="icon-button" aria-label="Mes anterior" onClick={() => changeMonth(-1)}><ChevronLeft size={18} aria-hidden="true" /></button>
        <button type="button" className="button secondary small" onClick={() => show(today)}>Hoy</button>
        <button type="button" className="icon-button" aria-label="Mes siguiente" onClick={() => changeMonth(1)}><ChevronRight size={18} aria-hidden="true" /></button>
      </div>
    </div>
    <p className="form-intro">{schedules.length ? `${countLabel(schedules.length)} por realizar` : 'Sin atenciones pendientes'}
      {overdue.length > 0 && <> · <button type="button" className="text-button" onClick={() => show(overdue[0])}>
        Ver vencidas ({overdue.reduce((total, day) => total + byDay.get(day)!.length, 0)})
      </button></>}
    </p>
    <div className="health-calendar-grid">
      {weekdays.map(name => <span key={name} className="health-calendar-weekday"><abbr title={name}>{name.slice(0, 3)}</abbr></span>)}
      {monthWeeks(month).map((week, index) => <Fragment key={`${month}-${index}`}>
        {week.map((day, weekday) => {
          if (!day) return <span key={weekday} className="health-calendar-blank" />;
          const items = byDay.get(day) ?? [];
          const open = selected === day;
          return <button key={day} type="button" aria-expanded={open} aria-controls={open ? detailId : undefined}
            aria-current={day === today ? 'date' : undefined}
            aria-label={`${dayTitle.format(new Date(day))}: ${items.length ? countLabel(items.length) : 'sin atenciones'}`}
            className={`health-calendar-day${items.length ? ' has-items' : ''}${items.length && day < today ? ' is-overdue' : ''}`}
            onClick={() => setSelected(open ? null : day)}>
            <span className="health-calendar-number">{Number(day.slice(8))}</span>
            {items.slice(0, 2).map(item => <span key={item.id} className="health-calendar-item">{time.format(new Date(item.due_at))} {kindLabel(item.kind)}</span>)}
            {items.length > 2 && <span className="health-calendar-more">+{items.length - 2} más</span>}
            {items.length > 0 && <span className="health-calendar-count">{items.length}</span>}
          </button>;
        })}
        {selected && week.includes(selected) && <section id={detailId} className="health-calendar-detail" aria-label={dayTitle.format(new Date(selected))}>
          <h4>{dayTitle.format(new Date(selected))}</h4>
          {byDay.get(selected)?.map(item => <article key={item.id}>
            <div className="v3-change-header">
              <div><strong>{kindLabel(item.kind)}</strong><small>{time.format(new Date(item.due_at))} h{selected < today && ' · Vencida'}</small></div>
              {actions?.(item)}
            </div>
            <p>{item.description}</p>
          </article>) ?? <p>Sin atenciones agendadas para este día.</p>}
        </section>}
      </Fragment>)}
    </div>
  </div>;
}
