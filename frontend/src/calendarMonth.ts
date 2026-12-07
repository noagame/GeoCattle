const pad = (value: number) => String(value).padStart(2, '0');

/** Semanas de lunes a domingo del mes `YYYY-MM`, con `null` fuera del mes. */
export function monthWeeks(month: string): (string | null)[][] {
  const [year, number] = month.split('-').map(Number);
  const blanks = (new Date(Date.UTC(year, number - 1, 1)).getUTCDay() + 6) % 7;
  const length = new Date(Date.UTC(year, number, 0)).getUTCDate();
  return Array.from({ length: Math.ceil((blanks + length) / 7) }, (_, week) => Array.from({ length: 7 }, (_, weekday) => {
    const day = week * 7 + weekday - blanks + 1;
    return day >= 1 && day <= length ? `${month}-${pad(day)}` : null;
  }));
}

export function shiftMonth(month: string, offset: number) {
  const [year, number] = month.split('-').map(Number);
  return new Date(Date.UTC(year, number - 1 + offset, 1)).toISOString().slice(0, 7);
}
