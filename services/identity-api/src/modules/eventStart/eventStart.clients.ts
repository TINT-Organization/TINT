import { env } from '../../config/env.js';
import { EventStartError, type EventStartDeps } from './eventStart.service.js';
import { create as createInvitation } from '../invitations/invitations.repo.js';
import { publishAnalyticsEvent } from '../analytics/analytics.events.js';
import { create as createRoom, softRemoveById } from '../rooms/rooms.repo.js';
import { getRedisClient } from '../tokens/revocation.js';
import { DependencyClientError, getBreaker } from '../../resilience/breakers.js';
/** Mismo TTL que `room:{id}:stream:enabled` (stream-core): 24 h. */
export const ROOM_KIND_TTL_SECONDS = 24 * 60 * 60;

type UpstreamName = 'sync' | 'social' | 'analytics' | 'stream';

/** `SET room:{id}:kind live EX 86400`: voice-core reconoce así las salas live (modo escenario). */
export async function markLiveRoom(roomId: string) {
  await getRedisClient().set(`room:${roomId}:kind`, 'live', 'EX', ROOM_KIND_TTL_SECONDS);
}

type ServiceResponse = Record<string, unknown>;

async function request(
  service: UpstreamName,
  baseUrl: string,
  path: string,
  options: RequestInit,
): Promise<ServiceResponse | null> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), env.SERVICE_CALL_TIMEOUT_MS);
  try {
    // Cortacircuitos por servicio (ADR 0038): con sync-core caído, crear salas falla al instante
    // en vez de esperar el timeout en cada intento. Un 4xx es de negocio y no abre el circuito.
    return await getBreaker(service).exec(async () => {
      const response = await fetch(`${baseUrl.replace(/\/$/, '')}${path}`, {
        ...options,
        signal: controller.signal,
        headers: { 'content-type': 'application/json', ...(options.headers ?? {}) },
      });
      const body = await response.json().catch(() => null);
      if (!response.ok) {
        const message = `${service} respondió ${response.status}`;
        throw response.status < 500 ? new DependencyClientError(message) : new Error(message);
      }
      return body as ServiceResponse | null;
    });
  } catch (error) {
    throw new EventStartError(service, error);
  } finally {
    clearTimeout(timeout);
    // Si el cortacircuitos respondió antes (timeout propio), se corta también la petición en vuelo.
    controller.abort();
  }
}

function client(service: UpstreamName, baseUrl: string) {
  return {
    start: async (roomId: string, hostId: string) =>
      request(service, baseUrl, `/internal/events/start/${encodeURIComponent(roomId)}`, {
        method: 'POST',
        body: JSON.stringify({ roomId, hostId }),
      }),
    stop: async (roomId: string) => {
      await request(service, baseUrl, `/internal/events/start/${encodeURIComponent(roomId)}`, {
        method: 'DELETE',
      });
    },
  };
}

export function defaultEventStartDeps(): EventStartDeps {
  return {
    createRoom,
    createInvitation,
    removeRoom: softRemoveById,
    services: {
      sync: client('sync', env.SYNC_CORE_URL),
      social: client('social', env.SOCIAL_CORE_URL),
      analytics: client('analytics', env.ANALYTICS_URL),
      stream: client('stream', env.STREAM_CORE_URL),
    },
    markLiveRoom,
    publishAnalyticsEvent,
    invitationTtlHours: Number.parseInt(env.INVITATION_DEFAULT_TTL_HOURS, 10),
  };
}
