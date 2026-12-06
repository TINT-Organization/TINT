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
