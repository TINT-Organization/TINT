import { Redis } from 'ioredis';
import { v4 as uuidv4 } from 'uuid';
import { env } from '../../config/env.js';
import { getBreaker } from '../../resilience/breakers.js';
import { logger } from '../../logging.js';

/** Subconjunto de ioredis que usa identity-api (permite inyectar un fake en pruebas). */
export type RedisLike = Pick<Redis, 'exists' | 'set' | 'publish' | 'xadd'>;

/** Opciones de construcción del cliente Redis; en modo Sentinel se descubre el primario. */
export interface RedisClientConfig {
  url: string;
  sentinels?: string[];
  masterName?: string;
  /** Tope de cada comando (R4, ADR 0038): libera el comando aunque Redis esté colgado. */
  commandTimeoutMs?: number;
}

/** Divide "host:puerto" en el par que espera ioredis para cada Sentinel. */
function parseSentinel(addr: string): { host: string; port: number } {
  const i = addr.lastIndexOf(':');
  if (i < 0) return { host: addr, port: 26379 };
  return { host: addr.slice(0, i), port: Number(addr.slice(i + 1)) || 26379 };
}

/**
 * Construye el cliente ioredis. Con una lista de Sentinels devuelve un cliente de
 * conmutación por error que descubre el primario por nombre (R3, patrón Cluster);
 * sin ella, uno de una sola instancia desde la URL. Siempre perezoso: no abre la
 * conexión hasta el primer comando.
 */
export function buildRedisClient(cfg: RedisClientConfig): Redis {
  const common = { lazyConnect: true, maxRetriesPerRequest: 2, commandTimeout: cfg.commandTimeoutMs };
  if (cfg.sentinels && cfg.sentinels.length > 0) {
    return new Redis({
      ...common,
      sentinels: cfg.sentinels.map(parseSentinel),
      name: cfg.masterName,
    });
  }
  return new Redis(cfg.url, common);
}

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
    // Una instancia o Sentinel (R3), siempre perezoso. commandTimeout libera el comando en ioredis
    // aunque el cortacircuitos ya haya respondido (Redis pausado: no hay error de red).
    const sentinels = env.REDIS_SENTINEL_ADDRS
      ? env.REDIS_SENTINEL_ADDRS.split(',').map((s) => s.trim()).filter(Boolean)
      : undefined;
    const redis = buildRedisClient({
      url: env.REDIS_URL,
      sentinels,
      masterName: env.REDIS_MASTER_NAME,
      commandTimeoutMs: env.REDIS_CALL_TIMEOUT_MS,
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
