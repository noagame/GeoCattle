import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

const source = readFileSync(new URL('../src/calendarMonth.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
});
const { monthWeeks, shiftMonth } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);

test('el mes se divide en semanas de lunes a domingo', () => {
  const december = monthWeeks('2026-12');
  assert.deepEqual(december[0], [null, '2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04', '2026-12-05', '2026-12-06']);
  assert.deepEqual(december.at(-1), ['2026-12-28', '2026-12-29', '2026-12-30', '2026-12-31', null, null, null]);
  assert.equal(monthWeeks('2027-02').length, 4);
  assert.equal(monthWeeks('2026-11')[0][6], '2026-11-01');
  assert.equal(monthWeeks('2028-02').flat().filter(Boolean).length, 29);
});

test('la navegación de meses cruza el año', () => {
  assert.equal(shiftMonth('2026-12', 1), '2027-01');
  assert.equal(shiftMonth('2026-01', -1), '2025-12');
});
