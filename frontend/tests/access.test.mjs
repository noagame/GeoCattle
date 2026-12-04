import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

const source = readFileSync(new URL('../src/access.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
});
const { allowedPages, can } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);

const farm = 'f1';
const pages = (capabilities, farm_id = farm, submissions = false) => [...allowedPages({ capabilities, farm_id }, { submissions })].sort();

test('el dueño con predio ve la gestión completa del predio', () => {
  const owner = pages(['farm.manage', 'farm.write', 'reports.herd', 'changes.propose', 'changes.review']);
  for (const page of ['overview', 'hardware', 'devices', 'team', 'settings', 'export', 'farms', 'changes', 'reports']) {
    assert.ok(owner.includes(page), page);
  }
  assert.ok(!owner.includes('admin'));
});

test('el trabajador y el veterinario ven fichas y solicitudes, no la gestión', () => {
  const worker = pages(['farm.write', 'reports.herd', 'changes.propose', 'changes.track']);
  assert.deepEqual(worker, ['animals', 'changes', 'events', 'health', 'notices', 'overview', 'profile', 'reports', 'support']);
});

test('el visitante solo consulta el predio', () => {
  assert.deepEqual(pages([]), ['animals', 'events', 'notices', 'overview', 'profile', 'support']);
});

test('el administrador sin predio abre el panel global y soporte', () => {
  const admin = pages(['platform.admin', 'farm.manage', 'audit.platform'], null);
  assert.deepEqual(admin, ['admin', 'audit', 'farms', 'owners', 'profile', 'support', 'support-admin', 'users']);
});

test('Mis envíos aparece solo cuando la réplica lo habilita', () => {
  assert.ok(pages([], farm, true).includes('submissions'));
  assert.ok(!pages([], farm, false).includes('submissions'));
});

test('sin permisos declarados no se concede nada', () => {
  assert.equal(can(undefined, 'farm.manage'), false);
  assert.equal(can({}, 'farm.manage'), false);
});
