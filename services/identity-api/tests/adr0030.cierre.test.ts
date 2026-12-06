import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import request from 'supertest';
import jwt from 'jsonwebtoken';

// Cierre de la transición de ADR 0030 (paso 3). Aunque el entorno del proceso aún traiga
// `JWT_LEGACY_AUDIENCE=tint:room` (un `.env` viejo), identity-api ya no la conoce: ni la emite ni
// la acepta (AC5). Se fija antes de importar la app, que es cuando se parsea el entorno.
vi.hoisted(() => {
  process.env.JWT_LEGACY_AUDIENCE = 'tint:room';
});

vi.mock('../src/middlewares/auth.js', () => ({
  requireAuthHost: vi.fn((req: any, res: any, next: any) => {
    const header: string = req.headers.authorization ?? '';
    if (!header.startsWith('Bearer ')) return res.status(401).json({ error: 'Unauthorized' });
    req.user = { id: 'host-1', providerSub: 'fb-sub-1', email: 'h@t.c', displayName: 'Ana Host' };
    next();
  }),
}));

vi.mock('../src/modules/rooms/rooms.repo.js', () => ({
  create: vi.fn(),
  listByHost: vi.fn(),
  findById: vi.fn(),
  isOwner: vi.fn(),
  softRemoveById: vi.fn(),
  updateTitle: vi.fn(),
  setMedia: vi.fn(),
}));

vi.mock('../src/modules/guests/guestSessions.repo.js', () => ({
  create: vi.fn(),
  findByJti: vi.fn(),
  listByRoom: vi.fn(),
  listByRoomAndSub: vi.fn(),
  setRevoked: vi.fn(),
  listActiveByRoom: vi.fn(),
  setRevokedMany: vi.fn(),
}));

vi.mock('../src/modules/bans/roomBans.repo.js', () => ({
  create: vi.fn(),
  findByRoomAndDevice: vi.fn(),
  findByRoomAndSub: vi.fn(),
  listByRoom: vi.fn(),
  removeById: vi.fn(),
}));

import app from '../src/app.js';
import { env } from '../src/config/env.js';
import { findById, isOwner } from '../src/modules/rooms/rooms.repo.js';
import { findByJti } from '../src/modules/guests/guestSessions.repo.js';
import { findByRoomAndDevice, findByRoomAndSub } from '../src/modules/bans/roomBans.repo.js';
import { setRedisClient } from '../src/modules/tokens/revocation.js';
import { issueGuestToken } from '../src/modules/auth/auth.service.js';

const ROOM_ID = '11111111-2222-4333-8444-555555555555';
const firebaseToken = `${Buffer.from('{"alg":"RS256","typ":"JWT"}').toString('base64url')}.${Buffer.from('{"sub":"fb-sub-1"}').toString('base64url')}.firma`;

function legacyGuestToken() {
  const claims = { sub: 'guest:x', room_id: ROOM_ID, role: 'participant', nick: 'Bea', jti: 'jti-legado' };
  return jwt.sign(claims, env.JWT_SECRET, { algorithm: 'HS256', issuer: env.JWT_ISSUER, audience: 'tint:room', expiresIn: 3600 });
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(findById).mockResolvedValue({ id: ROOM_ID, hostId: 'host-1', title: 'Sala', status: 'active', kind: 'watch' } as any);
  vi.mocked(isOwner).mockResolvedValue(true);
  vi.mocked(findByJti).mockResolvedValue(null as any);
  vi.mocked(findByRoomAndDevice).mockResolvedValue(null as any);
  vi.mocked(findByRoomAndSub).mockResolvedValue(null as any);
  setRedisClient({ exists: vi.fn(async () => 0), xadd: vi.fn(async () => '1-0') } as any);
});

afterEach(() => {
  setRedisClient(null);
});

describe('ADR 0030, paso 3: sin tickets legados ni audiencia legada', () => {
  it('el entorno ya no expone JWT_LEGACY_AUDIENCE', () => {
    expect(env).not.toHaveProperty('JWT_LEGACY_AUDIENCE');
  });

  it.each(['sync-ticket', 'analytics-ticket'])('POST /rooms/:id/%s ya no existe (404)', async (path) => {
    const res = await request(app).post(`/api/v1/rooms/${ROOM_ID}/${path}`).set('Authorization', `Bearer ${firebaseToken}`).send({});
    expect(res.status).toBe(404);
    expect(res.body.token).toBeUndefined();
  });

  it('el guest token lleva aud tint:api', () => {
    const { token, payload } = issueGuestToken(ROOM_ID, 'Bea');
    expect(payload.aud).toBe('tint:api');
    expect((jwt.decode(token) as any).aud).toBe('tint:api');
  });

  it('la autenticación REST del invitado rechaza un token tint:room (401)', async () => {
    const res = await request(app).post(`/api/v1/rooms/${ROOM_ID}/tickets/sync`).set('Authorization', `Bearer ${legacyGuestToken()}`).send({});
    expect(res.status).toBe(401);
    expect(res.body.token).toBeUndefined();
  });

  it.each([
    ['/api/v1/rooms/room-1/playback', false],
    ['/api/v1/voice/rooms/room-1/mutes/u', false],
    ['/ws/sync', true],
  ])('GET /internal/auth/check rechaza un token tint:room en %s (401, AC5)', async (uri, viaQuery) => {
    const token = legacyGuestToken();
    const req = request(app)
      .get('/api/v1/internal/auth/check')
      .set('X-Forwarded-Uri', viaQuery ? `${uri}?token=${token}` : uri);
    const res = viaQuery ? await req : await req.set('Authorization', `Bearer ${token}`);
    expect(res.status).toBe(401);
  });
});
