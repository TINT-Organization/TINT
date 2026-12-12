/**
 * Cortacircuitos de identity-api, uno por dependencia (ADR 0038). Uno por dependencia y no por
 * llamada: si Redis cae, la revocación, las colas y la bitácora dejan de esperarlo a la vez.
 */
import { ReplyError } from 'ioredis';
import { env } from '../config/env.js';
import { CircuitBreaker, type CircuitSnapshot } from './circuitBreaker.js';

export type DependencyName = 'redis' | 'minio' | 'sync' | 'social' | 'analytics' | 'stream';

/** Un error con esta marca es de negocio (4xx de otro servicio, objeto inexistente): no abre el circuito. */
export class DependencyClientError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'DependencyClientError';
  }
}

const notClientError = (err: unknown) => !(err instanceof DependencyClientError);
/**
 * Redis: un `ReplyError` (WRONGTYPE, OOM de un stream…) es una respuesta de un Redis vivo y no abre
 * el circuito; la revocación no debe cortarse porque falle un `XADD` de la bitácora. Cuentan los
 * errores de conexión y los timeouts.
 */
const redisFailure = (err: unknown) => notClientError(err) && !(err instanceof (ReplyError as new () => Error));

function timeoutFor(name: DependencyName) {
  if (name === 'redis') return env.REDIS_CALL_TIMEOUT_MS;
  if (name === 'minio') return env.MINIO_CALL_TIMEOUT_MS;
  return env.SERVICE_CALL_TIMEOUT_MS;
}

const breakers = new Map<DependencyName, CircuitBreaker>();

export function getBreaker(name: DependencyName): CircuitBreaker {
  let breaker = breakers.get(name);
  if (!breaker) {
    breaker = new CircuitBreaker({
      name,
      failureThreshold: env.CIRCUIT_FAILURE_THRESHOLD,
      openMs: env.CIRCUIT_OPEN_MS,
      callTimeoutMs: timeoutFor(name),
      isFailure: name === 'redis' ? redisFailure : notClientError,
    });
    breakers.set(name, breaker);
  }
  return breaker;
}

/** Estado de los cortacircuitos ya usados (para `/healthz` y los logs). */
export function breakerSnapshots(): CircuitSnapshot[] {
  return [...breakers.values()].map((breaker) => breaker.snapshot());
}

/** Pruebas: vuelve a cerrar todos los circuitos. */
export function resetBreakers() {
  for (const breaker of breakers.values()) breaker.reset();
}
