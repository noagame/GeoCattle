import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

const source = readFileSync(new URL('../src/farmData.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
});
const { FarmDataCache } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);

const path = '/v3/device-candidates?status=pending';
const context = 'predio';
const noop = () => {};

function setup(t) {
  const requests = [];
  const cache = new FarmDataCache((path, signal) => {
    const result = Promise.withResolvers();
    requests.push({ path, signal, ...result });
    return result.promise;
  });
  t.after(() => cache.dispose());
  return { cache, requests };
}

test('dos observadores comparten una petición simultánea y su resultado', async t => {
  const { cache, requests } = setup(t);
  const first = [];
  const second = [];
  cache.subscribe(path, context, 0, () => first.push(cache.snapshot(path, context)));
  cache.subscribe(path, context, 0, () => second.push(cache.snapshot(path, context)));
  assert.equal(requests.length, 1);
  assert.equal(cache.snapshot(path, context).loading, true);

  requests[0].resolve(['collar']);
  await Promise.resolve();
  assert.deepEqual(first, [{ data: ['collar'], error: '', loading: false }]);
  assert.equal(first[0], second[0]);
});

test('el sondeo usa un temporizador compartido y el menor intervalo activo', async t => {
  t.mock.timers.enable({ apis: ['setInterval'] });
  const { cache, requests } = setup(t);
  const stopWithoutPolling = cache.subscribe(path, context, 0, noop);
  const stopSlow = cache.subscribe(path, context, 30, () => {});
  const stopFast = cache.subscribe(path, context, 10, () => {});
  requests[0].resolve('inicial');
  await Promise.resolve();

  t.mock.timers.tick(9);
  assert.equal(requests.length, 1);
  t.mock.timers.tick(1);
  assert.equal(requests.length, 2);
  t.mock.timers.tick(20);
  assert.equal(requests.length, 2, 'el sondeo no duplica una consulta aún activa');
  requests[1].resolve('actualizado');
  await Promise.resolve();

  stopFast();
  t.mock.timers.tick(29);
  assert.equal(requests.length, 2);
  t.mock.timers.tick(1);
  assert.equal(requests.length, 3);
  requests[2].resolve('sondeo lento');
  await Promise.resolve();

  stopSlow();
  t.mock.timers.tick(100);
  assert.equal(requests.length, 3);
  stopWithoutPolling();
});

test('las invalidaciones del mismo turno recargan una vez y descartan la respuesta anterior', async t => {
  const { cache, requests } = setup(t);
  cache.subscribe(path, context, 0, noop);
  cache.reload(path, context);
  cache.reload(path, context);
  assert.equal(requests[0].signal.aborted, true);
  await Promise.resolve();
  assert.equal(requests.length, 2);

  requests[1].resolve('después de la escritura');
  await Promise.resolve();
  requests[0].resolve('antes de la escritura');
  await Promise.resolve();
  assert.deepEqual(cache.snapshot(path, context), { data: 'después de la escritura', error: '', loading: false });

  cache.reload(path, context);
  await Promise.resolve();
  assert.equal(cache.snapshot(path, context).loading, true);
  assert.equal(cache.snapshot(path, context).data, 'después de la escritura');
  requests[2].reject(new Error('Error de red'));
  await Promise.resolve();
  assert.deepEqual(cache.snapshot(path, context), { data: 'después de la escritura', error: 'Error de red', loading: false });
});

test('los resultados se aíslan por URL y contexto', async t => {
  const { cache, requests } = setup(t);
  const otherPath = '/v3/device-candidates?status=dismissed';
  cache.subscribe(path, 'A', 0, noop);
  cache.subscribe(path, 'B', 0, noop);
  cache.subscribe(otherPath, 'A', 0, noop);
  assert.deepEqual(requests.map(request => request.path), [path, path, otherPath]);
  requests[0].resolve('pendientes A');
  requests[2].resolve('descartados A');
  await Promise.resolve();
  assert.equal(cache.snapshot(path, 'B').data, null);
  requests[1].resolve('pendientes B');
  await Promise.resolve();
  assert.equal(cache.snapshot(path, 'A').data, 'pendientes A');
  assert.equal(cache.snapshot(path, 'B').data, 'pendientes B');
  assert.equal(cache.snapshot(otherPath, 'A').data, 'descartados A');
});

test('el cambio de predio pausa el sondeo y descarta una respuesta tardía del predio anterior', async t => {
  t.mock.timers.enable({ apis: ['setInterval'] });
  const previous = setup(t);
  const next = setup(t);
  previous.cache.subscribe(path, context, 10, noop);
  previous.cache.setPaused(true);
  assert.equal(previous.requests[0].signal.aborted, true);
  previous.cache.reload(path, context);
  t.mock.timers.tick(100);
  assert.equal(previous.requests.length, 1);

  next.cache.subscribe(path, context, 10, noop);
  assert.equal(next.cache.snapshot(path, context).data, null);
  previous.cache.dispose();
  previous.requests[0].resolve('predio anterior');
  next.requests[0].resolve('predio actual');
  await Promise.resolve();
  assert.equal(previous.cache.snapshot(path, context).data, null);
  assert.equal(next.cache.snapshot(path, context).data, 'predio actual');
});

test('si el cambio falla, la caché anterior vuelve a consultar y descarta su petición cancelada', async t => {
  const { cache, requests } = setup(t);
  cache.subscribe(path, context, 0, noop);
  cache.setPaused(true);
  cache.setPaused(false);
  assert.equal(requests.length, 2);
  requests[0].reject(new Error('Respuesta anterior'));
  await Promise.resolve();
  assert.deepEqual(cache.snapshot(path, context), { data: null, error: '', loading: true });
  requests[1].resolve('predio recuperado');
  await Promise.resolve();
  assert.equal(cache.snapshot(path, context).data, 'predio recuperado');
});

test('el último observador libera la consulta y una nueva visita vuelve a cargar', async t => {
  const { cache, requests } = setup(t);
  const stop = cache.subscribe(path, context, 0, noop);
  stop();
  await Promise.resolve();
  assert.equal(requests[0].signal.aborted, true);
  cache.subscribe(path, context, 0, noop);
  assert.equal(requests.length, 2);
});
