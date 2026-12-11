#!/usr/bin/env node
/**
 * Escenario R4 (ADR 0038): qué ve un cliente cuando Redis se cae o se cuelga.
 *
 * Cada `--interval-ms` manda una petición con un ticket HS256 con `jti`: cada una obliga a
 * identity-api a consultar la revocación en Redis. A los `--fail-at` segundos hace `docker pause`
 * (Redis colgado) o `docker stop` (Redis caído) del contenedor de Redis, y a los `--recover-at` lo
 * reanuda. Informa, por fase (antes, durante, después), latencia p50/p95/máx, códigos HTTP y cuántas
 * respuestas fueron de paso, rechazo (401), no disponible (503) o sin respuesta, y cuánto tarda en
 * volver la primera respuesta de paso tras la recuperación.
 *
 * Dos modos (`--via`):
 *   gateway  (por defecto) por la entrada real (nginx → Caddy): `GET /api/v1/r4-probe`, una ruta de
 *            identity-api que no existe. Caddy la protege con `forward_auth`, que llama a
 *            `/internal/auth/check` (consulta Redis); si deja pasar, identity-api responde 404 sin
 *            tocar Redis. Así la respuesta solo depende de la autenticación: 404 = pasó, 401 = el
 *            token se rechazó, 503 = no se pudo comprobar la revocación.
 *            Los tickets rotan entre `--subjects` usuarios para no chocar con el límite de Caddy
 *            por usuario (100 peticiones cada 10 s); el TLS autofirmado del borde se acepta.
 *   direct   contra una réplica sin gateway: `GET /api/v1/internal/auth/check` (204 = pasó).
 *
 * El contenedor de Redis se da con `--container` o se busca por el proyecto de Compose
 * (`--project`, servicio `redis`). Con `DOCKER_CONTEXT` actúa sobre un Docker remoto.
 * Usa el `jsonwebtoken` de services/identity-api (corre `npm ci` allí antes).
 *
 *   # stack de `make up` (proyecto tint), por https://localhost
 *   node bench/circuit_probe.mjs --base https://localhost --project tint --secret "$JWT_SECRET" \
 *     --action pause --seconds 20 --fail-at 5 --recover-at 12 --out bench/results/r4/pause-1.json
 *
 *   # banco aislado (bench/run.py --local --project tintp4), por https://localhost:8443
 *   node bench/circuit_probe.mjs --base https://localhost:8443 --project tintp4 --secret "$JWT_SECRET" --action stop
 *
 *   # una réplica suelta, sin gateway
 *   node bench/circuit_probe.mjs --via direct --base http://127.0.0.1:18081 --container r4-redis --secret "$JWT_SECRET"
 */
import { execFileSync } from 'node:child_process';
import { mkdirSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

const { values: opts } = parseArgs({
  options: {
    via: { type: 'string', default: 'gateway' },
    base: { type: 'string' },
    path: { type: 'string' },
    secret: { type: 'string' },
    container: { type: 'string' },
    project: { type: 'string' },
    action: { type: 'string', default: 'pause' },
    seconds: { type: 'string', default: '20' },
    'fail-at': { type: 'string', default: '5' },
    'recover-at': { type: 'string', default: '12' },
    'interval-ms': { type: 'string', default: '50' },
    subjects: { type: 'string', default: '8' },
    audience: { type: 'string', default: 'tint:api' },
    issuer: { type: 'string', default: 'tint-identity' },
    out: { type: 'string' },
  },
});

const MODES = {
  gateway: { base: 'https://localhost', path: '/api/v1/r4-probe', pass: 404 },
  direct: { base: 'http://127.0.0.1:8081', path: '/api/v1/internal/auth/check', pass: 204 },
};
const mode = MODES[opts.via];
const ACTIONS = { pause: ['pause', 'unpause'], stop: ['stop', 'start'] };
const [failCmd, recoverCmd] = ACTIONS[opts.action] ?? [];
const fail = (msg) => {
  console.error(msg);
  process.exit(2);
};
if (!mode) fail('--via debe ser gateway o direct');
if (!failCmd) fail('--action debe ser pause o stop');
if (!opts.secret) fail('Falta --secret (JWT_SECRET de identity-api)');
if (!opts.container && !opts.project) fail('Falta --container (contenedor de Redis) o --project (proyecto de Compose)');

const base = (opts.base ?? mode.base).replace(/\/+$/, '');
const path = opts.path ?? mode.path;
// El borde de desarrollo y el del banco usan un certificado autofirmado.
if (base.startsWith('https:')) process.env.NODE_TLS_REJECT_UNAUTHORIZED = '0';

function redisContainer() {
  if (opts.container) return opts.container;
  const names = execFileSync(
    'docker',
    [
      'ps', '-a', '--format', '{{.Names}}',
      '--filter', `label=com.docker.compose.project=${opts.project}`,
      '--filter', 'label=com.docker.compose.service=redis',
    ],
    { encoding: 'utf8' },
  )
    .split('\n')
    .filter(Boolean);
  if (names.length !== 1) fail(`Se esperaba un contenedor redis en el proyecto ${opts.project} y hay ${names.length}`);
  return names[0];
}
const container = redisContainer();

const identityDir = join(dirname(fileURLToPath(import.meta.url)), '..', 'services', 'identity-api');
const jwt = createRequire(join(identityDir, 'package.json'))('jsonwebtoken');
const tokens = Array.from({ length: Math.max(1, Number(opts.subjects)) }, (_, i) =>
  jwt.sign({ sub: `guest:r4-probe-${i}`, role: 'participant', room_id: 'r4-probe', jti: `r4-probe-${i}` }, opts.secret, {
    algorithm: 'HS256',
    issuer: opts.issuer,
    audience: opts.audience,
    expiresIn: 3600,
  }),
);

const seconds = Number(opts.seconds);
const failAt = Number(opts['fail-at']);
const recoverAt = Number(opts['recover-at']);
const t0 = Date.now();
const samples = [];
let sent = 0;

async function probe() {
  const token = tokens[sent++ % tokens.length];
  const start = Date.now();
  let status = 0;
  try {
    const res = await fetch(`${base}${path}`, {
      headers: { authorization: `Bearer ${token}`, 'x-forwarded-uri': '/api/v1/rooms/r4-probe' },
      signal: AbortSignal.timeout(10_000),
    });
    status = res.status;
    await res.arrayBuffer();
  } catch {
    status = 0; // sin respuesta en 10 s o conexión cortada
  }
  samples.push({ t: start - t0, ms: Date.now() - start, status });
}

const docker = (cmd) => execFileSync('docker', [cmd, container], { stdio: 'ignore' });
const inFlight = new Set();
let failed = false;
let recovered = false;
try {
  while (Date.now() - t0 < seconds * 1000) {
    const elapsed = (Date.now() - t0) / 1000;
    if (!failed && elapsed >= failAt) {
      docker(failCmd);
      failed = true;
    }
    if (!recovered && elapsed >= recoverAt) {
      docker(recoverCmd);
      recovered = true;
    }
    const p = probe();
    inFlight.add(p);
    p.finally(() => inFlight.delete(p));
    await new Promise((resolve) => setTimeout(resolve, Number(opts['interval-ms'])));
  }
  await Promise.all(inFlight);
} finally {
  // Pase lo que pase, Redis no se queda pausado ni detenido.
  if (failed && !recovered) docker(recoverCmd);
}

function summarize(from, to) {
  const xs = samples.filter((s) => s.t >= from * 1000 && s.t < to * 1000);
  const ms = xs.map((s) => s.ms).sort((a, b) => a - b);
  const statuses = {};
  for (const s of xs) statuses[s.status] = (statuses[s.status] ?? 0) + 1;
  const pct = (p) => ms[Math.min(ms.length - 1, Math.floor(ms.length * p))];
  const count = (pred) => xs.filter(pred).length;
  return {
    n: xs.length,
    p50_ms: pct(0.5),
    p95_ms: pct(0.95),
    max_ms: ms.at(-1),
    passed: count((s) => s.status === mode.pass),
    rejected_401: count((s) => s.status === 401),
    unavailable_503: count((s) => s.status === 503),
    no_response: count((s) => s.status === 0),
    statuses,
  };
}
const firstPass = samples.find((s) => s.t >= recoverAt * 1000 && s.status === mode.pass);
const result = {
  via: opts.via,
  target: `${base}${path}`,
  redis_container: container,
  action: opts.action,
  interval_ms: Number(opts['interval-ms']),
  fail_at_s: failAt,
  recover_at_s: recoverAt,
  pass_status: mode.pass,
  taken_at: new Date(t0).toISOString(),
  before: summarize(0, failAt),
  during: summarize(failAt, recoverAt),
  after: summarize(recoverAt, seconds),
  first_pass_after_recovery_s: firstPass ? Number((firstPass.t / 1000 - recoverAt).toFixed(2)) : null,
};
const text = JSON.stringify(result, null, 2);
if (opts.out) {
  mkdirSync(dirname(opts.out), { recursive: true });
  writeFileSync(opts.out, `${text}\n`);
}
console.log(text);
