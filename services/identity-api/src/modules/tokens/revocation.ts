import { Redis } from 'ioredis';
import { v4 as uuidv4 } from 'uuid';
import { env } from '../../config/env.js';
import { getBreaker } from '../../resilience/breakers.js';
import { logger } from '../../logging.js';

/** Subconjunto de ioredis que usa identity-api (permite inyectar un fake en pruebas). */
export type RedisLike = Pick<Redis, 'exists' | 'set' | 'publish' | 'xadd'>;

const GUARDED_COMMANDS = ['exists', 'set', 'publish', 'xadd'] as const;
const REDIS_ERROR_LOG_INTERVAL_MS = 10_000;

let raw: RedisLike | null = null;
let guarded: RedisLike | null = null;

/**
 * Cada comando pasa por el cortacircuitos `redis` (ADR 0038): con Redis caído o colgado, los
 * comandos fallan en `REDIS_CALL_TIMEOUT_MS` como mucho y, tras varios fallos seguidos, se
 * rechazan al instante sin tocar la red hasta la siguiente prueba.
 */
function guard(client: RedisLike): RedisLike {
  const breaker = getBreaker('redis');
  const wrapped: Record<string, unknown> = {};
  for (const command of GUARDED_COMMANDS) {
    wrapped[command] = (...args: unknown[]) =>
      breaker.exec(() => (client[command] as (...a: unknown[]) => Promise<unknown>)(...args));
  }
  return wrapped as unknown as RedisLike;
}

export function getRedisClient(): RedisLike {
  if (!raw) {
    // lazyConnect: no abre la conexión hasta el primer comando. commandTimeout libera el comando
    // en ioredis aunque el cortacircuitos ya haya respondido (Redis pausado: no hay error de red).
    const redis = new Redis(env.REDIS_URL, {
      lazyConnect: true,
      maxRetriesPerRequest: 2,
      commandTimeout: env.REDIS_CALL_TIMEOUT_MS,
    });
    // Sin oyente, ioredis escribe "Unhandled error event" en cada reintento de conexión. Un warn
    // estructurado cada REDIS_ERROR_LOG_INTERVAL_MS como mucho: el circuito ya registra la caída.
    let lastLogged = 0;
    redis.on('error', (err: Error) => {
      const now = Date.now();
      if (now - lastLogged < REDIS_ERROR_LOG_INTERVAL_MS) return;
      lastLogged = now;
      logger.warn('redis: error de conexión', { error: err.message });
    });
    raw = redis;
  }
  if (!guarded) guarded = guard(raw);
  return guarded;
}

/** Inyección para pruebas (null restaura el cliente por defecto). Cierra el circuito de Redis. */
export function setRedisClient(next: RedisLike | null) {
  raw = next;
  guarded = null;
  getBreaker('redis').reset();
}

type Closable = { status?: string; quit?: () => Promise<unknown>; disconnect?: () => void };

/** Cierre ordenado: `QUIT` si la conexión está lista; si no, la corta sin esperar. Nunca lanza. */
export async function closeRedisClient() {
  const client = raw as Closable | null;
  raw = null;
  guarded = null;
  if (!client) return;
  try {
    if (client.status === 'ready' && client.quit) await client.quit();
    else client.disconnect?.();
  } catch {
    // Redis ya caído: no hay nada que cerrar.
  }
}

/** Clave compartida con sync-core (contrato v2 §5). */
export function revokedKey(jti: string) {
  return `token:revoked:${jti}`;
}

export async function isTokenRevoked(jti: string): Promise<boolean> {
  return (await getRedisClient().exists(revokedKey(jti))) > 0;
}

/** `SET token:revoked:{jti} 1 EXAT <exp>`: la marca vive exactamente lo que viviría el token. */
export async function markTokenRevoked(jti: string, expSeconds: number) {
  await getRedisClient().set(revokedKey(jti), '1', 'EXAT', expSeconds);
}

/**
 * Publica en `room:{roomId}:sync` el evento REVOKED del contrato v2 §5 para que
 * sync-core cierre (código 4001) las conexiones con ese jti. Devuelve el JSON publicado.
 */
export async function publishRevoked(roomId: string, jti: string) {
  const now = new Date().toISOString();
  const message = JSON.stringify({
    event_id: uuidv4(),
    type: 'REVOKED',
    room_id: roomId,
    jti,
    position_ms: 0,
    version: 0,
    occurred_at: now,
    received_at: now,
  });
  await getRedisClient().publish(`room:${roomId}:sync`, message);
  return message;
}
