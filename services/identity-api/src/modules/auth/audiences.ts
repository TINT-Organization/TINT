import { env } from '../../config/env.js';

/**
 * Una audiencia por servicio (ADR 0030, mínimo privilegio): un ticket emitido para un servicio
 * no abre ningún otro. identity-api usa la suya (`JWT_AUDIENCE`, `tint:api`).
 */
export const TICKET_SERVICES = ['sync', 'social', 'voice', 'stream', 'analytics'] as const;
export type TicketService = (typeof TICKET_SERVICES)[number];

/** Servicios para los que un invitado puede pedir ticket (analytics es solo del host). */
export const GUEST_TICKET_SERVICES: ReadonlySet<TicketService> = new Set(['sync', 'social', 'voice', 'stream']);

export function isTicketService(value: unknown): value is TicketService {
  return typeof value === 'string' && (TICKET_SERVICES as readonly string[]).includes(value);
}

export function serviceAudience(service: TicketService) {
  return `tint:${service}`;
}

/**
 * Audiencias que acepta un verificador: la propia y, solo mientras `JWT_LEGACY_AUDIENCE` tenga
 * valor, la legada (transición). Vacía = desactivada: falla cerrado.
 */
export function acceptedAudiences(primary: string): [string, ...string[]] {
  const legacy = env.JWT_LEGACY_AUDIENCE;
  return legacy && legacy !== primary ? [primary, legacy] : [primary];
}

/** Audiencia de los tokens viejos (guest token, sync-ticket, analytics-ticket) mientras dure la transición. */
export function legacyAudienceOr(fallback: string) {
  return env.JWT_LEGACY_AUDIENCE || fallback;
}

const ANALYTICS_ROUTE = /^\/api\/v1\/rooms\/[^/]+\/(kpis|reactions\/heatmap|timeline)$/;

function isUnder(path: string, base: string) {
  return path === base || path.startsWith(`${base}/`);
}

/**
 * Ruta de `X-Forwarded-Uri` tal como la enruta Caddy: sin query ni fragmento, decodificada una vez,
 * en minúsculas (sus matchers `path` no distinguen mayúsculas), con las barras repetidas fundidas y
 * los segmentos `.`/`..` resueltos. `null` si falta, no empieza por `/`, la codificación está mal
 * formada o los `..` salen de la raíz (falla cerrado).
 */
export function normalizeRoutePath(uri: string | undefined): string | null {
  if (!uri) return null;
  const end = uri.search(/[?#]/);
  const raw = end < 0 ? uri : uri.slice(0, end);
  if (!raw.startsWith('/')) return null;
  let decoded: string;
  try {
    decoded = decodeURIComponent(raw);
  } catch {
    return null;
  }
  const segments: string[] = [];
  const parts = decoded.toLowerCase().replace(/\/+/g, '/').split('/').slice(1);
  for (const [index, part] of parts.entries()) {
    const last = index === parts.length - 1;
    if (part === '..') {
      if (segments.length === 0) return null;
      segments.pop();
      if (last) segments.push('');
    } else if (part === '.') {
      if (last) segments.push('');
    } else {
      segments.push(part);
    }
  }
  return `/${segments.join('/')}`;
}

/**
 * Audiencia que espera el gateway (`forward_auth`) según la ruta original (`X-Forwarded-Uri`),
 * normalizada como la enruta Caddy (`normalizeRoutePath`): `/api/v1/%73ocial/...` o `/WS/SYNC`
 * esperan la audiencia del servicio al que de verdad llegan. Cualquier otra ruta `/api/`, la de
 * identity-api. Sin cabecera, con una ruta que no se puede normalizar o con un `/ws/*` que no es de
 * ningún servicio no hay audiencia: `null` (falla cerrado, 401).
 */
export function audienceForRoute(uri: string | undefined): string | null {
  const path = normalizeRoutePath(uri);
  if (path === null) return null;
  if (isUnder(path, '/ws/sync')) return serviceAudience('sync');
  if (isUnder(path, '/ws/social') || path.startsWith('/api/v1/social/')) return serviceAudience('social');
  if (isUnder(path, '/ws/voice') || path.startsWith('/api/v1/voice/')) return serviceAudience('voice');
  if (path.startsWith('/api/v1/stream/')) return serviceAudience('stream');
  if (ANALYTICS_ROUTE.test(path)) return serviceAudience('analytics');
  if (path.startsWith('/ws/')) return null;
  return env.JWT_AUDIENCE;
}
