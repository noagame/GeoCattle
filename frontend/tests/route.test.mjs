import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

function moduleUrl(name, imports = {}) {
  const source = readFileSync(new URL(`../src/${name}.ts`, import.meta.url), 'utf8');
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 },
  });
  const resolved = outputText.replace(/from (['"])(\.\/[^'"]+)\1/g, (_, quote, path) => `from ${quote}${imports[path]}${quote}`);
  return `data:text/javascript;base64,${Buffer.from(resolved).toString('base64')}`;
}

const access = moduleUrl('access');
const { accessPages } = await import(access);
const { formatRoute, parseRoute } = await import(moduleUrl('route', { './access': access }));

test('las páginas conocidas conservan su hash y un destino desconocido abre el panel', () => {
  for (const page of accessPages) {
    assert.equal(formatRoute(page), `#${page}`);
    assert.equal(parseRoute(`#${page}`).page, page);
  }
  assert.equal(formatRoute(''), '');
  assert.equal(parseRoute('').pageName, '');
  assert.equal(parseRoute('#desconocida').page, 'overview');
});

test('reportes y aprobaciones conservan los identificadores codificados', () => {
  const id = 'id 1+2/3&4?5';
  const reports = formatRoute({ page: 'reports', animal: id });
  const changes = formatRoute({ page: 'changes', request: id });
  assert.equal(reports, '#reports?animal=id%201%2B2%2F3%264%3F5');
  assert.equal(changes, '#changes?request=id%201%2B2%2F3%264%3F5');
  assert.equal(parseRoute(reports).reportAnimal, id);
  assert.equal(parseRoute(changes).requestId, id);
  assert.equal(parseRoute('#reports').reportAnimal, '');
  assert.equal(parseRoute('#changes').requestId, null);
});

test('el mapa conserva coordenadas, etiqueta y fecha de la posición', () => {
  const focus = { latitude: -38.7, longitude: -72.6, label: 'Última posición + A', observed_at: '2026-11-25T10:00:00-03:00' };
  const hash = formatRoute({ page: 'overview', focus });
  assert.equal(hash, '#overview?lat=-38.7&lng=-72.6&label=%C3%9Altima+posici%C3%B3n+%2B+A&at=2026-11-25T10%3A00%3A00-03%3A00');
  assert.deepEqual(parseRoute(hash).mapFocus, focus);
  assert.deepEqual(parseRoute('#overview?lat=0&lng=0').mapFocus,
    { latitude: 0, longitude: 0, label: 'Posición seleccionada', observed_at: null });
  assert.equal(parseRoute('#overview?lat=-90&lng=180&label=' + 'a'.repeat(130)).mapFocus.label.length, 120);
});

test('el mapa ignora coordenadas ausentes, vacías, fuera de rango o no finitas', () => {
  for (const query of ['lat=0', 'lng=0', 'lat=&lng=0', 'lat=0&lng=+', 'lat=91&lng=0', 'lat=0&lng=-180.1',
    'lat=NaN&lng=0', 'lat=0&lng=Infinity', 'lat=0&lng=sur']) {
    assert.equal(parseRoute(`#overview?${query}`).mapFocus, null, query);
  }
});

test('el alta USB admite identificadores válidos y ambos extremos del intervalo', () => {
  for (const interval_seconds of [30, 86400]) {
    const collar = { hardware_id: 'ABC-12_usb', interval_seconds };
    const hash = formatRoute({ page: 'devices', collar });
    assert.equal(hash, `#devices?usb_collar=ABC-12_usb&interval=${interval_seconds}`);
    assert.deepEqual(parseRoute(hash).usbCollar, collar);
  }
});

test('el alta USB ignora identificadores o intervalos inválidos', () => {
  for (const query of ['interval=30', 'usb_collar=A', 'usb_collar=&interval=30', 'usb_collar=A+B&interval=30',
    'usb_collar=12345678901234567&interval=30', 'usb_collar=A%2FB&interval=30', 'usb_collar=A&interval=',
    'usb_collar=A&interval=29', 'usb_collar=A&interval=86401', 'usb_collar=A&interval=30.5', 'usb_collar=A&interval=NaN']) {
    assert.equal(parseRoute(`#devices?${query}`).usbCollar, undefined, query);
  }
});

test('invitaciones y restablecimiento aceptan los enlaces actuales y heredados', () => {
  const token = 'uno +/=%?&dos';
  const encoded = 'uno%20%2B%2F%3D%25%3F%26dos';
  for (const page of ['enrol', 'reset']) {
    for (const legacy of [false, true]) {
      const hash = formatRoute({ page, token, legacy });
      assert.equal(hash, legacy ? `#${page}=${encoded}` : `#${page}?token=${encoded}`);
      assert.equal(parseRoute(hash)[`${page}Token`], token);
    }
    for (const hash of [`#${page}=`, `#${page}=%ZZ`, `#${page}?token=`, `#${page}?other=abc`]) {
      assert.equal(parseRoute(hash)[`${page}Token`], '', hash);
    }
  }
  assert.equal(parseRoute('#profile?token=otro').resetToken, '');
});

test('se conservan los accesos a borradores y al cambio de correo', () => {
  const drafts = formatRoute({ page: 'health', drafts: true });
  const email = formatRoute({ page: 'support', kind: 'change_email' });
  assert.equal(drafts, '#health?drafts');
  assert.equal(email, '#support?kind=change_email');
  assert.equal(parseRoute(drafts).showDrafts, true);
  assert.equal(parseRoute('#health').showDrafts, false);
  assert.equal(parseRoute(email).changeEmail, true);
  assert.equal(parseRoute('#support?kind=access_issue').changeEmail, false);
});
