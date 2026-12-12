import { Redis } from 'ioredis';
import { v4 as uuidv4 } from 'uuid';
import { env } from '../../config/env.js';

/** Subconjunto de ioredis que usa identity-api (permite inyectar un fake en pruebas). */
export type RedisLike = Pick<Redis, 'exists' | 'set' | 'publish' | 'xadd'>;

/** Opciones de construcción del cliente Redis; en modo Sentinel se descubre el primario. */
export interface RedisClientConfig {
  url: string;
  sentinels?: string[];
  masterName?: string;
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
  const common = { lazyConnect: true, maxRetriesPerRequest: 2 };
  if (cfg.sentinels && cfg.sentinels.length > 0) {
    return new Redis({
      ...common,
      sentinels: cfg.sentinels.map(parseSentinel),
      name: cfg.masterName,
    });
  }
  return new Redis(cfg.url, common);
}

let client: RedisLike | null = null;

export function getRedisClient(): RedisLike {
  if (!client) {
    const sentinels = env.REDIS_SENTINEL_ADDRS
      ? env.REDIS_SENTINEL_ADDRS.split(',').map((s) => s.trim()).filter(Boolean)
      : undefined;
    client = buildRedisClient({ url: env.REDIS_URL, sentinels, masterName: env.REDIS_MASTER_NAME });
  }
  return client;
}

/** Inyección para pruebas (null restaura el cliente por defecto). */
export function setRedisClient(next: RedisLike | null) {
  client = next;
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
