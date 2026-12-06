import { describe, it, expect } from 'vitest';
import jwt from 'jsonwebtoken';
import { env } from '../src/config/env.js';
import { rejectionReason, verifyOwnToken } from '../src/modules/auth/ownToken.js';

const claims = { sub: 'guest:1', role: 'participant', room_id: 'room-1', jti: 'jti-1' };
const sign = (opts: jwt.SignOptions = {}, secret = env.JWT_SECRET) =>
  jwt.sign(claims, secret, { algorithm: 'HS256', issuer: env.JWT_ISSUER, audience: 'tint:sync', expiresIn: 60, ...opts });

function reasonOf(token: string, ignoreExpiration = false) {
  try {
    verifyOwnToken(token, 'tint:sync', ignoreExpiration);
    return 'ok';
  } catch (err) {
    return rejectionReason(err);
  }
}

describe('verifyOwnToken + rejectionReason (escenario 4)', () => {
  it('acepta un HS256 propio válido', () => {
    expect(reasonOf(sign())).toBe('ok');
  });

  it('clasifica cada rechazo sin mirar el token', () => {
    expect(reasonOf(sign({}, 'otro-secreto-xxxxxxxxxxxxxxxxxxxxxxxxxx'))).toBe('bad_signature');
    expect(reasonOf(sign({ audience: 'tint:api' }))).toBe('wrong_audience');
    expect(reasonOf(sign({ issuer: 'otro' }))).toBe('wrong_issuer');
    expect(reasonOf(sign({ expiresIn: -1 }))).toBe('expired');
    expect(reasonOf(sign({ notBefore: 3600 }))).toBe('not_active');
    expect(reasonOf('no-es-un-jwt')).toBe('malformed');
    const noExp = jwt.sign(claims, env.JWT_SECRET, { algorithm: 'HS256', issuer: env.JWT_ISSUER, audience: 'tint:sync' });
    expect(reasonOf(noExp)).toBe('missing_exp');
    expect(reasonOf(noExp, true)).toBe('missing_exp');
    const textExp = jwt.sign(
      JSON.stringify({ ...claims, exp: '9999999999', iss: env.JWT_ISSUER, aud: 'tint:sync' }),
      env.JWT_SECRET,
      { algorithm: 'HS256' },
    );
    expect(reasonOf(textExp)).toBe('missing_exp');
    expect(reasonOf(textExp, true)).toBe('missing_exp');
    const hs512 = jwt.sign(claims, env.JWT_SECRET, { algorithm: 'HS512', issuer: env.JWT_ISSUER, audience: 'tint:sync', expiresIn: 60 });
    expect(reasonOf(hs512)).toBe('wrong_algorithm');
  });

  it('un error desconocido se clasifica como invalid_token', () => {
    expect(rejectionReason(new Error('otra cosa'))).toBe('invalid_token');
    expect(rejectionReason(new jwt.JsonWebTokenError('algo raro'))).toBe('invalid_token');
    expect(rejectionReason('texto')).toBe('invalid_token');
  });
});
