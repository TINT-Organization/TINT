import { Request, Response, NextFunction } from 'express';
import jwt from 'jsonwebtoken';
import { env } from '../config/env.js';
import { isTokenRevoked } from '../modules/tokens/revocation.js';
import { audienceForRoute, normalizeRoutePath } from '../modules/auth/audiences.js';
import { rejectionReason, verifyOwnToken, type RejectionReason } from '../modules/auth/ownToken.js';
import { auditDenied } from '../modules/audit/audit.events.js';
import { logger } from '../logging.js';
import { requireAuthHost } from './auth.js';
import { serviceUnavailable } from '../resilience/http.js';
import { CircuitOpenError } from '../resilience/circuitBreaker.js';

function bearer(req: Request) {
  const header = req.headers.authorization;
  return header && header.startsWith('Bearer ') ? header.substring(7) : null;
}

function forwardedUri(req: Request) {
  const uri = req.headers['x-forwarded-uri'];
  return typeof uri === 'string' ? uri : undefined;
}

/**
 * Token de un handshake WebSocket que llega por el gateway. El navegador no puede mandar
 * `Authorization` al abrir un WebSocket, así que la web lo pone en `?token=` y Caddy
 * (`forward_auth`) reenvía la URI original en `X-Forwarded-Uri`. Solo vale para `/ws/*`:
 * la API REST siempre usa `Authorization`.
 */
function websocketToken(req: Request) {
  const uri = forwardedUri(req);
  if (!uri || !normalizeRoutePath(uri)?.startsWith('/ws/')) return null;
  const query = uri.indexOf('?');
  if (query < 0) return null;
  return new URLSearchParams(uri.slice(query + 1)).get('token') || null;
}

/** Firma, emisor, audiencia y `exp` de un HS256 propio. La audiencia es la de la ruta (ADR 0030). */
function verifyRouteToken(token: string, audience: string, ignoreExpiration = false) {
  return verifyOwnToken(token, audience, ignoreExpiration);
}

/** Lo que se registra de una petición rechazada: nunca el token ni la query. */
interface CheckContext {
  audience: string | null;
  route: string | null;
}

/**
 * 401 del `forward_auth`. Deja rastro (escenario 4): un `warn` con el motivo, la audiencia
 * esperada y la ruta normalizada (sin query, que en `/ws/*` lleva el token), y `access.denied` en
 * `audit:events` sin actor (el token no está verificado; el `sub` del invitado nunca va a la bitácora).
 * Sin token o con uno que ni siquiera es un JWT solo hay log: no es un intento con credencial y
 * auditarlo dejaría que un escaneo anónimo inundara la bitácora.
 */
const UNAUDITED_REASONS: ReadonlySet<RejectionReason> = new Set(['missing_token', 'malformed']);

function unauthorized(res: Response, reason: RejectionReason, ctx: CheckContext) {
  logger.warn('auth/check: token rechazado', {
    reason,
    expected_audience: ctx.audience,
    route: ctx.route,
  });
  if (!UNAUDITED_REASONS.has(reason)) void auditDenied({});
  return res.status(401).json({ error: 'Invalid token' });
}

/**
 * Redis no respondió (o su circuito está abierto, ADR 0038) y no se puede saber si el token fue
 * revocado. Falla cerrado, como exige el escenario 4: no se deja pasar un token sin comprobarlo.
 * Pero responde 503 con `Retry-After` y no 401: el token no es inválido y el cliente no debe
 * cerrar la sesión. Tampoco se audita: la bitácora va por el mismo Redis.
 */
function revocationUnavailable(res: Response, err: unknown, ctx: CheckContext) {
  // Con el circuito abierto, una línea por petición inundaría el log: la apertura ya quedó registrada.
  const log = err instanceof CircuitOpenError ? logger.debug : logger.warn;
  log('auth/check: no se pudo comprobar la revocación', {
    route: ctx.route,
    error: (err as Error)?.message ?? String(err),
  });
  return serviceUnavailable(res, err);
}

/**
 * En `/ws/*` se exige la firma, el emisor, la audiencia y un `exp` numérico, pero no se rechazan la
 * caducidad ni la revocación: cada servicio vuelve a verificar el token y, tras el upgrade, cierra
 * con `4003` o `4001`. Si el gateway respondiera 401 antes del upgrade el navegador solo vería
 * `1006`, reintentaría sin fin y no podría mostrar el aviso (lección de ADR 0014).
 */
function checkWebsocketToken(token: string, ctx: CheckContext, res: Response) {
  const decoded = jwt.decode(token, { complete: true }) as jwt.Jwt | null;
  if (!decoded) return unauthorized(res, 'malformed', ctx);
  if (decoded.header?.alg !== 'HS256') return unauthorized(res, 'wrong_algorithm', ctx);
  if (!ctx.audience) return unauthorized(res, 'no_route_audience', ctx);
  try {
    const payload = verifyRouteToken(token, ctx.audience, true);
    if (!payload.sub) {
      return unauthorized(res, 'missing_sub', ctx);
    }
    return forwardTokenIdentity(res, payload);
  } catch (err) {
    return unauthorized(res, rejectionReason(err), ctx);
  }
}

function forwardIdentity(res: Response, identity: Record<string, unknown>) {
  const headers: Record<string, string> = {};
  for (const [name, value] of Object.entries(identity)) {
    if (typeof value === 'string' && value.length > 0) {
      headers[name] = value;
    }
  }
  return res.set(headers).status(204).end();
}

function forwardTokenIdentity(res: Response, payload: jwt.JwtPayload) {
  return forwardIdentity(res, {
    'X-User-Id': payload.sub,
    'X-User-Sub': payload.sub,
    'X-User-Role': payload.role,
    'X-User-Room-Id': payload.room_id,
    'X-User-Nick': payload.nick,
  });
}

/**
 * `forward_auth` de Caddy. La audiencia esperada sale de la ruta original (`X-Forwarded-Uri`,
 * ADR 0030): un ticket de un servicio no abre otro, ni a identity-api.
 */
export async function centralTokenCheck(req: Request, res: Response, next: NextFunction) {
  const uri = forwardedUri(req);
  const ctx: CheckContext = { audience: audienceForRoute(uri), route: normalizeRoutePath(uri) };
  const token = bearer(req);
  if (!token) {
    const wsToken = websocketToken(req);
    return wsToken ? checkWebsocketToken(wsToken, ctx, res) : unauthorized(res, 'missing_token', ctx);
  }

  const decoded = jwt.decode(token, { complete: true }) as jwt.Jwt | null;
  if (!decoded?.header?.alg) return unauthorized(res, 'malformed', ctx);
  if (!ctx.audience) return unauthorized(res, 'no_route_audience', ctx);

  if (decoded.header.alg === 'HS256') {
    let payload: jwt.JwtPayload;
    try {
      payload = verifyRouteToken(token, ctx.audience);
    } catch (err) {
      return unauthorized(res, rejectionReason(err), ctx);
    }
    if (!payload.sub) return unauthorized(res, 'missing_sub', ctx);
    if (payload.jti) {
      let revoked: boolean;
      try {
        revoked = await isTokenRevoked(payload.jti);
      } catch (err) {
        return revocationUnavailable(res, err, ctx);
      }
      if (revoked) return unauthorized(res, 'revoked', ctx);
    }
    return forwardTokenIdentity(res, payload);
  }

  if (decoded.header.alg !== 'RS256' && decoded.header.alg !== 'none') {
    return unauthorized(res, 'wrong_algorithm', ctx);
  }
  // ID token de Firebase del host: RS256 o, solo en modo emulador, `none` (requireAuthHost decide,
  // y registra y audita sus propios 401). Solo hacia rutas de identity-api: los demás servicios
  // piden su ticket (ADR 0030).
  if (ctx.audience !== env.JWT_AUDIENCE) {
    return unauthorized(res, 'host_token_not_allowed', ctx);
  }
  return requireAuthHost(req, res, () => {
    const user = req.user;
    if (!user) {
      return unauthorized(res, 'invalid_token', ctx);
    }
    return forwardIdentity(res, {
      'X-User-Id': user.id,
      'X-User-Sub': user.providerSub,
      'X-User-Role': 'host',
    });
  });
}
