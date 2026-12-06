import jwt from 'jsonwebtoken';
import { env } from '../../config/env.js';

/**
 * Verifica un HS256 propio: firma con `JWT_SECRET`, `iss` y `aud`. Además exige un `exp` numérico
 * (escenario 4): `jsonwebtoken` acepta tokens sin `exp`, que no caducarían nunca. Con
 * `ignoreExpiration` (handshakes `/ws/*`) no se rechaza la caducidad, pero el `exp` sigue siendo
 * obligatorio.
 */
export function verifyOwnToken(
  token: string,
  audience: string | [string, ...string[]],
  ignoreExpiration = false,
): jwt.JwtPayload {
  const payload = jwt.verify(token, env.JWT_SECRET, {
    algorithms: ['HS256'],
    issuer: env.JWT_ISSUER,
    audience,
    ignoreExpiration,
  });
  if (typeof payload === 'string' || typeof payload.exp !== 'number' || !Number.isFinite(payload.exp)) {
    throw new jwt.JsonWebTokenError('jwt exp required');
  }
  return payload;
}

/** Motivo de un rechazo, para logs y métricas. Nunca incluye el token ni sus claims. */
export type RejectionReason =
  | 'missing_token'
  | 'malformed'
  | 'wrong_algorithm'
  | 'bad_signature'
  | 'wrong_audience'
  | 'wrong_issuer'
  | 'expired'
  | 'not_active'
  | 'missing_exp'
  | 'missing_sub'
  | 'missing_claims'
  | 'wrong_role'
  | 'revoked'
  | 'no_route_audience'
  | 'host_token_not_allowed'
  | 'invalid_token';

const MESSAGE_REASONS: Array<[RegExp, RejectionReason]> = [
  [/^invalid signature$/, 'bad_signature'],
  [/^jwt audience invalid/, 'wrong_audience'],
  [/^jwt issuer invalid/, 'wrong_issuer'],
  [/^invalid algorithm$/, 'wrong_algorithm'],
  [/^(jwt exp required|invalid exp value)$/, 'missing_exp'],
  [/^(jwt malformed|invalid token|jwt must be provided|jwt signature is required)$/, 'malformed'],
];

/** Clasifica un error de `verifyOwnToken` / `jsonwebtoken`. */
export function rejectionReason(err: unknown): RejectionReason {
  if (err instanceof jwt.TokenExpiredError) return 'expired';
  if (err instanceof jwt.NotBeforeError) return 'not_active';
  if (err instanceof jwt.JsonWebTokenError) {
    const match = MESSAGE_REASONS.find(([pattern]) => pattern.test(err.message));
    if (match) return match[1];
  }
  return 'invalid_token';
}
