# Aplicación web

## Propósito y alcance

Vite sirve la interfaz React y los recursos en `public/`. `vite.config.ts` dirige `/api` al backend local en el puerto 8000. La navegación, la sesión y las consultas del predio se mantienen en `src/`.

## Guía de trabajo

- Si cambian las dependencias, conserva sincronizados `package.json` y `package-lock.json`. `npm ci` es el flujo reproducible de CI.
- Vite sirve la carpeta `.runtime/mapa-satelital/` de la raíz del repositorio en `/mapa-local/satelite/` en desarrollo y previsualización. El build excluye esta carpeta. Conserva el manifiesto, la atribución y la cuadrícula de respaldo. [Mapa satelital](../docs/MAPA_SATELITAL.md)
- Vite sirve igualmente `.runtime/mapa-osm/` en `/mapa-local/osm/`. El build excluye esta carpeta.

## Verificación

Desde `frontend/`, ejecuta `npm ci`, `npm test` y `npm run build`.

- `tests/route.test.mjs` verifica los enlaces por hash y sus parámetros.
- `tests/farmData.test.mjs` verifica consultas y sondeo compartidos, invalidación y aislamiento entre predios.
- `tests/geofenceDraft.test.mjs` cubre el borrador de geocercas. `tests/deviceCandidates.test.mjs` comprueba el escape de nombres en el inventario y el selector de predio.

## Child DOX Index

- [src/AGENTS.md](src/AGENTS.md) — interfaz, sesión, navegación, datos del predio, mapas, geocercas y telemetría.
