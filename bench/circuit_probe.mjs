#!/usr/bin/env node
/**
 * Escenario R4 (ADR 0038): qué responde identity-api cuando Redis se cae o se cuelga.
 *
 * Manda un `GET /api/v1/internal/auth/check` cada 50 ms con un ticket HS256 con `jti` (cada uno
 * consulta la revocación en Redis). A los `--fail-at` segundos hace `docker pause` (Redis colgado)
 * o `docker stop` (Redis caído) del contenedor dado, y a los `--recover-at` lo reanuda. Informa,
 * por fase (antes, durante, después), latencia p50/p95/máx y códigos HTTP, y cuánto tarda en volver
 * el primer 204 tras la recuperación.
 *
 * Usa el `jsonwebtoken` de services/identity-api (corre `npm ci` allí antes). Ejemplo, contra una
 * réplica levantada en local con `REDIS_URL` apuntando a un Redis en Docker:
 *
 *   node bench/circuit_probe.mjs --base http://127.0.0.1:18081 --secret "$JWT_SECRET" \
 *     --container r4-redis --action pause --seconds 20 --fail-at 5 --recover-at 12
 */
import { execFileSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

const { values: opts } = parseArgs({
  options: {
    base: { type: 'string', default: 'http://127.0.0.1:8081' },
    secret: { type: 'string' },
    container: { type: 'string' },
    action: { type: 'string', default: 'pause' },
    seconds: { type: 'string', default: '20' },
    'fail-at': { type: 'string', default: '5' },
    'recover-at': { type: 'string', default: '12' },
    'interval-ms': { type: 'string', default: '50' },
    audience: { type: 'string', default: 'tint:api' },
    issuer: { type: 'string', default: 'tint-identity' },
  },
});
if (!opts.secret || !opts.container) {
  console.error('Faltan --secret (JWT_SECRET de identity-api) y --container (contenedor de Redis)');
  process.exit(2);
}
const ACTIONS = { pause: ['pause', 'unpause'], stop: ['stop', 'start'] };
const [failCmd, recoverCmd] = ACTIONS[opts.action] ?? [];
if (!failCmd) {
  console.error('--action debe ser pause o stop');
  process.exit(2);
}

const identityDir = join(dirname(fileURLToPath(import.meta.url)), '..', 'services', 'identity-api');
const jwt = createRequire(join(identityDir, 'package.json'))('jsonwebtoken');
const token = jwt.sign({ sub: 'guest:probe', role: 'participant', room_id: 'probe', jti: 'jti-probe' }, opts.secret, {
  algorithm: 'HS256',
  issuer: opts.issuer,
  audience: opts.audience,
  expiresIn: 600,
});

const seconds = Number(opts.seconds);
const failAt = Number(opts['fail-at']);
const recoverAt = Number(opts['recover-at']);
const t0 = Date.now();
const samples = [];

async function probe() {
  const start = Date.now();
  let status = 0;
  try {
    const res = await fetch(`${opts.base}/api/v1/internal/auth/check`, {
      headers: { authorization: `Bearer ${token}`, 'x-forwarded-uri': '/api/v1/rooms/probe' },
      signal: AbortSignal.timeout(10_000),
    });
    status = res.status;
  } catch {
    status = 0; // sin respuesta en 10 s
  }
  samples.push({ t: start - t0, ms: Date.now() - start, status });
}

const inFlight = new Set();
let failed = false;
let recovered = false;
while (Date.now() - t0 < seconds * 1000) {
  const elapsed = (Date.now() - t0) / 1000;
  if (!failed && elapsed >= failAt) {
    execFileSync('docker', [failCmd, opts.container], { stdio: 'ignore' });
    failed = true;
  }
  if (!recovered && elapsed >= recoverAt) {
    execFileSync('docker', [recoverCmd, opts.container], { stdio: 'ignore' });
    recovered = true;
  }
  const p = probe();
  inFlight.add(p);
  p.finally(() => inFlight.delete(p));
  await new Promise((resolve) => setTimeout(resolve, Number(opts['interval-ms'])));
}
await Promise.all(inFlight);

function summarize(from, to) {
  const xs = samples.filter((s) => s.t >= from * 1000 && s.t < to * 1000);
  const ms = xs.map((s) => s.ms).sort((a, b) => a - b);
  const statuses = {};
  for (const s of xs) statuses[s.status] = (statuses[s.status] ?? 0) + 1;
  const pct = (p) => ms[Math.min(ms.length - 1, Math.floor(ms.length * p))];
  return { n: xs.length, p50_ms: pct(0.5), p95_ms: pct(0.95), max_ms: ms.at(-1), statuses };
}
const firstOk = samples.find((s) => s.t >= recoverAt * 1000 && s.status === 204);
console.log(
  JSON.stringify(
    {
      action: opts.action,
      before: summarize(0, failAt),
      during: summarize(failAt, recoverAt),
      after: summarize(recoverAt, seconds),
      first_204_after_recovery_s: firstOk ? Number((firstOk.t / 1000 - recoverAt).toFixed(2)) : null,
    },
    null,
    2,
  ),
);
