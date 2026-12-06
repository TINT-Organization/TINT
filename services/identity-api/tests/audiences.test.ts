import { describe, it, expect, afterEach } from 'vitest';
import { env } from '../src/config/env.js';
import {
  TICKET_SERVICES,
  isTicketService,
  serviceAudience,
  acceptedAudiences,
  legacyAudienceOr,
  audienceForRoute,
} from '../src/modules/auth/audiences.js';

afterEach(() => {
  env.JWT_LEGACY_AUDIENCE = undefined;
});

describe('audiencias por servicio (ADR 0030)', () => {
  it('reconoce solo los cinco servicios', () => {
    expect(TICKET_SERVICES).toEqual(['sync', 'social', 'voice', 'stream', 'analytics']);
    for (const s of TICKET_SERVICES) expect(isTicketService(s)).toBe(true);
    expect(isTicketService('api')).toBe(false);
    expect(isTicketService('room')).toBe(false);
    expect(isTicketService('toString')).toBe(false);
  });

  it('cada servicio tiene su audiencia tint:<servicio>', () => {
    expect(serviceAudience('voice')).toBe('tint:voice');
    expect(serviceAudience('analytics')).toBe('tint:analytics');
  });

  it('sin JWT_LEGACY_AUDIENCE solo se acepta la audiencia propia', () => {
    expect(acceptedAudiences('tint:sync')).toEqual(['tint:sync']);
    expect(legacyAudienceOr('tint:sync')).toBe('tint:sync');
  });

  it('con JWT_LEGACY_AUDIENCE se acepta además la legada', () => {
    env.JWT_LEGACY_AUDIENCE = 'tint:room';
    expect(acceptedAudiences('tint:sync')).toEqual(['tint:sync', 'tint:room']);
    expect(legacyAudienceOr('tint:sync')).toBe('tint:room');
  });

  it.each([
    ['/ws/sync?room_id=r&token=x', 'tint:sync'],
    ['/ws/sync/', 'tint:sync'],
    ['/ws/social?token=x', 'tint:social'],
    ['/api/v1/social/rooms/r/chat', 'tint:social'],
    ['/ws/voice?token=x', 'tint:voice'],
    ['/api/v1/voice/rooms/r/mutes/u', 'tint:voice'],
    ['/api/v1/stream/whip/r', 'tint:stream'],
    ['/api/v1/rooms/r-1/kpis', 'tint:analytics'],
    ['/api/v1/rooms/r-1/reactions/heatmap?bucket=5', 'tint:analytics'],
    ['/api/v1/rooms/r-1/timeline', 'tint:analytics'],
    ['/api/v1/rooms/r-1/playback', 'tint:api'],
    ['/api/v1/rooms', 'tint:api'],
    ['/api/v1/rooms/r-1/kpis/extra', 'tint:api'],
  ])('%s → %s', (uri, audience) => {
    expect(audienceForRoute(uri)).toBe(audience);
  });

  it('sin X-Forwarded-Uri (o vacía) no hay audiencia: falla cerrado (escenario 4)', () => {
    expect(audienceForRoute(undefined)).toBeNull();
    expect(audienceForRoute('')).toBeNull();
  });

  // Caddy enruta sobre la ruta decodificada, limpia y sin distinguir mayúsculas: la audiencia se
  // elige sobre esa misma ruta para que un ticket tint:api no llegue a otro servicio disfrazado.
  it.each([
    ['/api/v1/%73ocial/rooms/x/chat', 'tint:social'],
    ['/WS/SYNC', 'tint:sync'],
    ['/Ws/Sync?token=x', 'tint:sync'],
    ['/api/v1/rooms/../social/rooms/x/chat', 'tint:social'],
    ['/api/v1/rooms/%2e%2e/social/rooms/x/chat', 'tint:social'],
    ['//ws/sync', 'tint:sync'],
    ['/ws//sync?token=x', 'tint:sync'],
    ['/api/v1/./voice/rooms/r/mutes/u', 'tint:voice'],
    ['/API/V1/STREAM/whip/r', 'tint:stream'],
    ['/api/v1/rooms/x/%6bpis', 'tint:analytics'],
    // Como el path_regexp de Caddy: la barra final no es la ruta de analytics.
    ['/api/v1/rooms/x/kpis/', 'tint:api'],
    ['/api/v1/rooms/x/playback', 'tint:api'],
  ])('normaliza %s → %s', (uri, audience) => {
    expect(audienceForRoute(uri)).toBe(audience);
  });

  it.each([
    ['codificación mal formada', '/api/v1/%zz/rooms'],
    ['codificación incompleta', '/ws/sync%'],
    ['sale de la raíz', '/../ws/sync'],
    ['sale de la raíz codificado', '/api/../../ws/sync'],
    ['no empieza por /', 'ws/sync'],
  ])('%s → null (falla cerrado)', (_label, uri) => {
    expect(audienceForRoute(uri)).toBeNull();
  });

  it('un /ws/* desconocido no tiene audiencia (falla cerrado)', () => {
    expect(audienceForRoute('/ws/otro?token=x')).toBeNull();
    expect(audienceForRoute('/ws/syncx')).toBeNull();
  });
});
