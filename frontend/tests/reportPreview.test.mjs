import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, readdirSync, rmdirSync, writeFileSync, unlinkSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import ts from 'typescript';

const compiledDir = mkdtempSync(fileURLToPath(new URL('./.report-preview-', import.meta.url)));
let displayCell, visibleColumns;
try {
  for (const fileName of ['api.ts', 'farmData.ts', 'mirror.ts', 'ui.tsx', 'v3types.ts', 'ReportDownloads.tsx', 'V3Reports.tsx']) {
    const source = readFileSync(new URL(`../src/${fileName}`, import.meta.url), 'utf8');
    const { outputText } = ts.transpileModule(source, {
      fileName, compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022, jsx: ts.JsxEmit.ReactJSX },
    });
    writeFileSync(join(compiledDir, fileName.replace(/\.tsx?$/, '.mjs')), outputText.replace(/from (['"])\.\/([^'"]+)\1/g, 'from $1./$2.mjs$1'));
  }
  ({ displayCell, visibleColumns } = await import(pathToFileURL(join(compiledDir, 'V3Reports.mjs')).href));
} finally {
  for (const fileName of readdirSync(compiledDir)) unlinkSync(join(compiledDir, fileName));
  rmdirSync(compiledDir);
}

test('la vista previa muestra fechas, decimales y vacíos en formato local', () => {
  const zone = 'America/Santiago';
  assert.equal(displayCell('2026-11-30T22:15:00-03:00', zone), '30-11-2026, 22:15');
  assert.equal(displayCell('2026-11-28', zone), '28-11-2026');
  assert.equal(displayCell('483.5', zone), (483.5).toLocaleString('es-CL'));
  assert.equal(displayCell('', zone), '—');
  assert.equal(displayCell('000213412', zone), '000213412');
});

test('la vista previa oculta identificadores internos y columnas vacías, salvo el puesto', () => {
  const columns = ['Puesto', 'DIIO', 'Evento ID', 'Producto', 'Evento de respaldo ID', 'Descripción'];
  const items = [['', '1', 'uuid', '', '', 'Examen'], ['', '2', 'uuid', '', '', 'Vacuna']];
  assert.deepEqual(visibleColumns(columns, items).map(index => columns[index]), ['Puesto', 'DIIO', 'Descripción']);
});
