import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import jwt from 'jsonwebtoken';
import { centralTokenCheck } from '../src/middlewares/centralAuth.js';
import { env } from '../src/config/env.js';
import { logger } from '../src/logging.js';
import { auditDenied } from '../src/modules/audit/audit.events.js';

vi.mock('../src/modules/audit/audit.events.js', () => ({
  auditDenied: vi.fn(async () => undefined),
}));

vi.mock('../src/modules/tokens/revocation.js', () => ({
  isTokenRevoked: vi.fn(async () => false),
}));

// El ID token de Firebase lo verifica requireAuthHost; aquí solo importa a qué rutas llega.
vi.mock('../src/middlewares/auth.js', () => ({
  requireAuthHost: vi.fn((req: any, _res: any, next: any) => {
    req.user = { id: 'host-1', providerSub: 'fb-sub-1' };
    next();
  }),
}));

function mockResponse() {
  const response: any = {};
  response.status = vi.fn().mockReturnValue(response);
  response.json = vi.fn().mockReturnValue(response);
  response.set = vi.fn().mockReturnValue(response);
  response.end = vi.fn().mockReturnValue(response);
  return response;
}

function requestWithToken(token: string, uri = '/api/v1/rooms/room-1') {
  return { headers: { authorization: `Bearer ${token}`, 'x-forwarded-uri': uri } } as any;
}

describe('centralTokenCheck', () => {
  it('returns the verified identity for a valid gateway token', async () => {
    const token = jwt.sign(
      { sub: 'guest:1', role: 'participant', room_id: 'room-1', nick: 'Ada', jti: 'jti-1' },
      env.JWT_SECRET,
      { issuer: env.JWT_ISSUER, audience: env.JWT_AUDIENCE, expiresIn: '5m' },
    );
    const response = mockResponse();

    await centralTokenCheck(requestWithToken(token), response, vi.fn());

    expect(response.status).toHaveBeenCalledWith(204);
    expect(response.set).toHaveBeenCalledWith({
      'X-User-Id': 'guest:1',
      'X-User-Sub': 'guest:1',
      'X-User-Role': 'participant',
      'X-User-Room-Id': 'room-1',
      'X-User-Nick': 'Ada',
    });
  });

  it('rejects an expired token with 401', async () => {
    const token = jwt.sign({ sub: 'guest:1' }, env.JWT_SECRET, {
      issuer: env.JWT_ISSUER,
      audience: env.JWT_AUDIENCE,
      expiresIn: -1,
    });
    const response = mockResponse();

    await centralTokenCheck(requestWithToken(token), response, vi.fn());

    expect(response.status).toHaveBeenCalledWith(401);
    expect(response.json).toHaveBeenCalledWith({ error: 'Invalid token' });
  });
});
// WebSocket por el gateway: el navegador no puede mandar Authorization en el handshake, así que la
// web pone el token en `?token=` y Caddy (forward_auth) lo reenvía en X-Forwarded-Uri.
function wsRequest(uri: string, extra: Record<string, string> = {}) {
  return { headers: { 'x-forwarded-uri': uri, ...extra } } as any;
}

function roomToken(
  claims: Record<string, unknown> = {},
  expiresIn: string | number = '5m',
  secret = env.JWT_SECRET,
  audience: string = env.JWT_AUDIENCE,
) {
  return jwt.sign(
    { sub: 'guest:1', role: 'participant', room_id: 'room-1', nick: 'Ada', jti: 'jti-1', ...claims },
    secret,
    { issuer: env.JWT_ISSUER, audience, expiresIn: expiresIn as any },
  );
}

const ticket = (audience: string, expiresIn: string | number = '5m') => roomToken({}, expiresIn, env.JWT_SECRET, audience);

describe('centralTokenCheck · exp obligatorio (escenario 4)', () => {
  const claims = { sub: 'guest:1', role: 'participant', room_id: 'room-1', nick: 'Ada', jti: 'jti-1' };
  const noExp = (audience: string) =>
    jwt.sign(claims, env.JWT_SECRET, { algorithm: 'HS256', issuer: env.JWT_ISSUER, audience });

  it('rechaza con 401 un HS256 sin exp en una ruta REST', async () => {
    const response = mockResponse();
    await centralTokenCheck(
      { headers: { authorization: `Bearer ${noExp('tint:api')}`, 'x-forwarded-uri': '/api/v1/rooms/room-1' } } as any,
      response,
      vi.fn(),
    );
    expect(response.status).toHaveBeenCalledWith(401);
  });

  it('rechaza con 401 un HS256 sin exp en un handshake /ws/* (aunque allí se ignore la caducidad)', async () => {
    const response = mockResponse();
    await centralTokenCheck(
      { headers: { 'x-forwarded-uri': `/ws/sync?token=${noExp('tint:sync')}` } } as any,
      response,
      vi.fn(),
    );
    expect(response.status).toHaveBeenCalledWith(401);
  });

  it('rechaza con 401 un exp no numérico', async () => {
    // Payload en texto: jsonwebtoken no valida los claims y deja pasar un exp de texto.
    const token = jwt.sign(
      JSON.stringify({ ...claims, exp: '9999999999', iss: env.JWT_ISSUER, aud: 'tint:sync' }),
      env.JWT_SECRET,
      { algorithm: 'HS256' },
    );
    const response = mockResponse();
    await centralTokenCheck({ headers: { 'x-forwarded-uri': `/ws/sync?token=${token}` } } as any, response, vi.fn());
    expect(response.status).toHaveBeenCalledWith(401);
  });
});

describe('centralTokenCheck · WebSocket handshakes', () => {
  it('accepts the room token from the ?token= query of a /ws/* upgrade', async () => {
    const response = mockResponse();
    await centralTokenCheck(wsRequest(`/ws/sync?room_id=room-1&token=${ticket('tint:sync')}`), response, vi.fn());
    expect(response.status).toHaveBeenCalledWith(204);
    expect(response.set).toHaveBeenCalledWith(expect.objectContaining({ 'X-User-Room-Id': 'room-1', 'X-User-Role': 'participant' }));
  });

  it('lets an expired but genuine token through so the service can close with 4003', async () => {
    const response = mockResponse();
    await centralTokenCheck(wsRequest(`/ws/social?token=${ticket('tint:social', -1)}`), response, vi.fn());
    expect(response.status).toHaveBeenCalledWith(204);
  });

  it('lets a revoked token through so the service can close with 4001', async () => {
    const { isTokenRevoked } = await import('../src/modules/tokens/revocation.js');
    vi.mocked(isTokenRevoked).mockResolvedValueOnce(true);
    const response = mockResponse();
    await centralTokenCheck(wsRequest(`/ws/voice?token=${ticket('tint:voice')}`), response, vi.fn());
    expect(response.status).toHaveBeenCalledWith(204);
  });

  it('rejects a /ws/* token with a forged signature', async () => {
    const response = mockResponse();
    await centralTokenCheck(wsRequest(`/ws/sync?token=${roomToken({}, '5m', 'not-the-secret', 'tint:sync')}`), response, vi.fn());
    expect(response.status).toHaveBeenCalledWith(401);
  });

  it('rejects an unsigned (alg none) token on /ws/*', async () => {
    const forged = `${Buffer.from('{"alg":"none","typ":"JWT"}').toString('base64url')}.${Buffer.from('{"sub":"x"}').toString('base64url')}.`;
    const response = mockResponse();
    await centralTokenCheck(wsRequest(`/ws/sync?token=${forged}`), response, vi.fn());
    expect(response.status).toHaveBeenCalledWith(401);
  });

  it('rejects a /ws/* handshake without token', async () => {
    const response = mockResponse();
    await centralTokenCheck(wsRequest('/ws/sync?room_id=room-1'), response, vi.fn());
    expect(response.status).toHaveBeenCalledWith(401);
  });

  it('ignores ?token= outside /ws/* (REST must use Authorization)', async () => {
    const response = mockResponse();
    await centralTokenCheck(wsRequest(`/api/v1/rooms?token=${roomToken()}`), response, vi.fn());
    expect(response.status).toHaveBeenCalledWith(401);
  });

  it('still rejects an expired Bearer token on REST', async () => {
    const response = mockResponse();
    await centralTokenCheck(
      wsRequest('/api/v1/rooms/room-1/playback', { authorization: `Bearer ${roomToken({}, -1)}` }),
      response,
      vi.fn(),
    );
    expect(response.status).toHaveBeenCalledWith(401);
  });
});

// ADR 0030: la audiencia esperada depende de la ruta original (X-Forwarded-Uri).
describe('centralTokenCheck · audiencia por ruta (ADR 0030)', () => {
  const firebaseToken = () =>
    `${Buffer.from('{"alg":"RS256","typ":"JWT"}').toString('base64url')}.${Buffer.from('{"sub":"fb-sub-1"}').toString('base64url')}.firma`;

  async function check(uri: string, token: string, viaQuery = false) {
    const response = mockResponse();
    const headers: Record<string, string> = { 'x-forwarded-uri': viaQuery ? `${uri}?token=${token}` : uri };
    if (!viaQuery) headers.authorization = `Bearer ${token}`;
    await centralTokenCheck({ headers } as any, response, vi.fn());
    return response.status.mock.calls[0][0];
  }

  beforeEach(async () => {
    // En /ws/* la revocación no se consulta: un mockResolvedValueOnce de otra prueba quedaría pendiente.
    const { isTokenRevoked } = await import('../src/modules/tokens/revocation.js');
    vi.mocked(isTokenRevoked).mockReset();
    vi.mocked(isTokenRevoked).mockResolvedValue(false);
  });

  const routes: Array<[string, string, boolean]> = [
    ['/ws/sync', 'tint:sync', true],
    ['/ws/social', 'tint:social', true],
    ['/ws/voice', 'tint:voice', true],
    ['/api/v1/social/rooms/room-1/chat', 'tint:social', false],
    ['/api/v1/voice/rooms/room-1/mutes/u', 'tint:voice', false],
    ['/api/v1/stream/whep/room-1', 'tint:stream', false],
    ['/api/v1/rooms/room-1/kpis', 'tint:analytics', false],
    ['/api/v1/rooms/room-1/reactions/heatmap', 'tint:analytics', false],
    ['/api/v1/rooms/room-1/timeline', 'tint:analytics', false],
    ['/api/v1/rooms/room-1/playback', 'tint:api', false],
  ];

  it.each(routes)('%s acepta su audiencia (%s)', async (uri, audience, viaQuery) => {
    expect(await check(uri, ticket(audience), viaQuery)).toBe(204);
  });

  it.each(routes)('%s rechaza con 401 un HS256 de cualquier otra audiencia (AC2)', async (uri, audience, viaQuery) => {
    const others = ['tint:api', 'tint:sync', 'tint:social', 'tint:voice', 'tint:stream', 'tint:analytics', 'tint:room'].filter(
      (a) => a !== audience,
    );
    for (const other of others) {
      expect(await check(uri, ticket(other), viaQuery)).toBe(401);
    }
  });

  it('rechaza la audiencia legada tint:room en cualquier ruta (AC5, cierre de la transición)', async () => {
    expect(await check('/ws/sync', ticket('tint:room'), true)).toBe(401);
    expect(await check('/api/v1/voice/rooms/room-1/mutes/u', ticket('tint:room'))).toBe(401);
    expect(await check('/api/v1/rooms/room-1/playback', ticket('tint:room'))).toBe(401);
  });

  it('un /ws/* que no es de ningún servicio se rechaza (falla cerrado)', async () => {
    expect(await check('/ws/otro', ticket('tint:api'), true)).toBe(401);
  });

  it('sin X-Forwarded-Uri (o vacía) responde 401 con cualquier token (falla cerrado)', async () => {
    for (const token of [ticket('tint:api'), ticket('tint:sync'), firebaseToken()]) {
      for (const headers of [{}, { 'x-forwarded-uri': '' }]) {
        const response = mockResponse();
        await centralTokenCheck({ headers: { ...headers, authorization: `Bearer ${token}` } } as any, response, vi.fn());
        expect(response.status).toHaveBeenCalledWith(401);
      }
    }
  });

  const disguised = [
    '/api/v1/%73ocial/rooms/room-1/chat',
    '/API/V1/SOCIAL/rooms/room-1/chat',
    '/api/v1/rooms/../social/rooms/room-1/chat',
    '//api/v1/voice/rooms/room-1/mutes/u',
    '/api/v1/rooms/room-1/%6bpis',
    '/api/v1/%73tream/whip/room-1',
  ];

  it.each(disguised)('un guest token tint:api no pasa por la ruta disfrazada %s', async (uri) => {
    expect(await check(uri, ticket('tint:api'))).toBe(401);
  });

  it.each(disguised)('el ID token de Firebase no pasa por la ruta disfrazada %s', async (uri) => {
    expect(await check(uri, firebaseToken())).toBe(401);
  });

  it('un handshake /WS/SYNC disfrazado exige tint:sync', async () => {
    expect(await check('/WS/SYNC', ticket('tint:api'), true)).toBe(401);
    expect(await check('//ws/sync', ticket('tint:api'), true)).toBe(401);
    expect(await check('/WS/SYNC', ticket('tint:sync'), true)).toBe(204);
  });

  it('una ruta con codificación mal formada responde 401', async () => {
    expect(await check('/api/v1/%zz/rooms', ticket('tint:api'))).toBe(401);
  });

  it('el ID token de Firebase solo pasa hacia rutas de identity-api', async () => {
    const { requireAuthHost } = await import('../src/middlewares/auth.js');
    vi.mocked(requireAuthHost).mockClear();
    expect(await check('/api/v1/rooms/room-1', firebaseToken())).toBe(204);
    expect(requireAuthHost).toHaveBeenCalledTimes(1);
    for (const uri of ['/api/v1/voice/rooms/room-1/mutes/u', '/api/v1/stream/whip/room-1', '/api/v1/social/rooms/room-1/chat', '/api/v1/rooms/room-1/kpis']) {
      expect(await check(uri, firebaseToken())).toBe(401);
    }
    expect(requireAuthHost).toHaveBeenCalledTimes(1);
  });
});

// Escenario 4: cada rechazo deja rastro (log warn + access.denied), nunca con el token.
describe('centralTokenCheck · registra y audita los rechazos', () => {
  let warn: ReturnType<typeof vi.spyOn>;

  beforeEach(async () => {
    vi.mocked(auditDenied).mockClear();
    warn = vi.spyOn(logger, 'warn').mockImplementation(() => {});
    const { isTokenRevoked } = await import('../src/modules/tokens/revocation.js');
    vi.mocked(isTokenRevoked).mockReset();
    vi.mocked(isTokenRevoked).mockResolvedValue(false);
  });

  afterEach(() => {
    warn.mockRestore();
  });

  async function reject(headers: Record<string, string>, audited = true) {
    const response = mockResponse();
    await centralTokenCheck({ headers } as any, response, vi.fn());
    expect(response.status).toHaveBeenCalledWith(401);
    expect(warn).toHaveBeenCalledTimes(1);
    if (audited) {
      expect(auditDenied).toHaveBeenCalledTimes(1);
      expect(auditDenied).toHaveBeenCalledWith({});
    } else {
      expect(auditDenied).not.toHaveBeenCalled();
    }
    return warn.mock.calls[0][1] as Record<string, unknown>;
  }

  const bearerOn = (uri: string, token: string) => ({ authorization: `Bearer ${token}`, 'x-forwarded-uri': uri });
  const firebase = `${Buffer.from('{"alg":"RS256","typ":"JWT"}').toString('base64url')}.${Buffer.from('{"sub":"fb"}').toString('base64url')}.firma`;

  it.each([
    ['bad_signature', () => bearerOn('/api/v1/rooms/room-1', roomToken({}, '5m', 'otro-secreto-xxxxxxxxxxxxxxxxxxxxxxxxxx'))],
    ['wrong_audience', () => bearerOn('/api/v1/social/rooms/room-1/chat', ticket('tint:api'))],
    ['wrong_issuer', () => bearerOn('/api/v1/rooms/room-1', jwt.sign({ sub: 'g' }, env.JWT_SECRET, { issuer: 'otro', audience: 'tint:api', expiresIn: 60 }))],
    ['expired', () => bearerOn('/api/v1/rooms/room-1', ticket('tint:api', -1))],
    ['missing_exp', () => bearerOn('/api/v1/rooms/room-1', jwt.sign({ sub: 'g' }, env.JWT_SECRET, { issuer: env.JWT_ISSUER, audience: 'tint:api' }))],
    ['missing_sub', () => bearerOn('/api/v1/rooms/room-1', jwt.sign({ role: 'participant' }, env.JWT_SECRET, { issuer: env.JWT_ISSUER, audience: 'tint:api', expiresIn: 60 }))],
    ['no_route_audience', () => bearerOn('/ws/otro', ticket('tint:api'))],
    ['host_token_not_allowed', () => bearerOn('/api/v1/voice/rooms/room-1/mutes/u', firebase)],
  ])('%s', async (reason, headers) => {
    const fields = await reject(headers());
    expect(fields.reason).toBe(reason);
  });

  // Sin token o con basura no hay intento que auditar: solo log, para que un escaneo anónimo no
  // inunde audit:events (cada petición sin credencial a /api/* pasa por el forward_auth).
  it.each([
    ['missing_token', () => ({ 'x-forwarded-uri': '/api/v1/rooms/room-1' })],
    ['malformed', () => bearerOn('/api/v1/rooms/room-1', 'no-es-un-jwt')],
    ['malformed', () => ({ 'x-forwarded-uri': '/ws/sync?room_id=r&token=basura' })],
  ])('%s solo se registra, no se audita', async (reason, headers) => {
    const fields = await reject(headers(), false);
    expect(fields.reason).toBe(reason);
  });

  it('revoked', async () => {
    const { isTokenRevoked } = await import('../src/modules/tokens/revocation.js');
    vi.mocked(isTokenRevoked).mockResolvedValueOnce(true);
    const fields = await reject(bearerOn('/api/v1/rooms/room-1', ticket('tint:api')));
    expect(fields.reason).toBe('revoked');
  });

  it('en /ws/* registra la audiencia esperada y la ruta normalizada, nunca el token ni la query', async () => {
    const forged = roomToken({}, '5m', 'otro-secreto-xxxxxxxxxxxxxxxxxxxxxxxxxx', 'tint:sync');
    const fields = await reject({ 'x-forwarded-uri': `/WS/SYNC?room_id=room-1&token=${forged}` });
    expect(fields).toMatchObject({ reason: 'bad_signature', expected_audience: 'tint:sync', route: '/ws/sync' });
    const logged = JSON.stringify(warn.mock.calls);
    expect(logged).not.toContain(forged);
    expect(logged).not.toContain('token=');
  });

  it('con una ruta que no se puede normalizar no registra la cabecera cruda', async () => {
    const token = ticket('tint:api');
    const fields = await reject(bearerOn('/api/%zz?token=abc', token));
    expect(fields).toMatchObject({ reason: 'no_route_audience', route: null });
    expect(JSON.stringify(warn.mock.calls)).not.toContain(token);
  });

  it('un token válido no registra ni audita nada', async () => {
    const response = mockResponse();
    await centralTokenCheck({ headers: bearerOn('/api/v1/rooms/room-1', ticket('tint:api')) } as any, response, vi.fn());
    expect(response.status).toHaveBeenCalledWith(204);
    expect(warn).not.toHaveBeenCalled();
    expect(auditDenied).not.toHaveBeenCalled();
  });
});

describe('centralTokenCheck · Redis no disponible (ADR 0038)', () => {
  const ticket = () =>
    jwt.sign({ sub: 'guest:1', role: 'participant', room_id: 'room-1', jti: 'jti-1' }, env.JWT_SECRET, {
      algorithm: 'HS256',
      issuer: env.JWT_ISSUER,
      audience: env.JWT_AUDIENCE,
      expiresIn: 600,
    });

  afterEach(() => vi.restoreAllMocks());

  it('falla cerrado con 503 y Retry-After, no con 401, y no audita', async () => {
    const { isTokenRevoked } = await import('../src/modules/tokens/revocation.js');
    const { CircuitOpenError } = await import('../src/resilience/circuitBreaker.js');
    vi.mocked(isTokenRevoked).mockRejectedValueOnce(new CircuitOpenError('redis', 2_500));
    const warn = vi.spyOn(logger, 'warn').mockImplementation(() => {});
    const debug = vi.spyOn(logger, 'debug').mockImplementation(() => {});
    vi.mocked(auditDenied).mockClear();
    const response = mockResponse();

    await centralTokenCheck(requestWithToken(ticket()), response, vi.fn());

    expect(response.status).toHaveBeenCalledWith(503);
    expect(response.status).not.toHaveBeenCalledWith(204);
    expect(response.set).toHaveBeenCalledWith('Retry-After', '3');
    expect(auditDenied).not.toHaveBeenCalled();
    // Circuito abierto: debug, no warn (una línea por petición inundaría el log).
    expect(warn).not.toHaveBeenCalled();
    expect(debug).toHaveBeenCalledWith(
      'auth/check: no se pudo comprobar la revocación',
      expect.objectContaining({ route: '/api/v1/rooms/room-1', error: 'redis: circuito abierto' }),
    );
  });

  it('un error de Redis sin circuito abierto también es 503 (Retry-After 1)', async () => {
    const { isTokenRevoked } = await import('../src/modules/tokens/revocation.js');
    vi.mocked(isTokenRevoked).mockRejectedValueOnce(new Error('ECONNREFUSED'));
    const warn = vi.spyOn(logger, 'warn').mockImplementation(() => {});
    const response = mockResponse();

    await centralTokenCheck(requestWithToken(ticket()), response, vi.fn());

    expect(response.status).toHaveBeenCalledWith(503);
    expect(response.set).toHaveBeenCalledWith('Retry-After', '1');
    expect(warn).toHaveBeenCalledWith('auth/check: no se pudo comprobar la revocación', expect.objectContaining({ error: 'ECONNREFUSED' }));
  });
});
