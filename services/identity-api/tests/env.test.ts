import { describe, it, expect, vi } from 'vitest';
import { loadEnv, parseEnv } from '../src/config/env.js';

const SECRET = 'test-jwt-secret-xxxxxxxxxxxxxxxxxxxxxxxxxx';
const base = { FIREBASE_PROJECT_ID: 'demo-tint', JWT_SECRET: SECRET };

describe('parseEnv: modo Firebase Auth Emulator (ADR 0024)', () => {
  it('sin FIREBASE_AUTH_EMULATOR_HOST el modo emulador queda desactivado', () => {
    expect(parseEnv({ ...base }).FIREBASE_AUTH_EMULATOR_HOST).toBeUndefined();
  });

  it('una cadena vacía cuenta como desactivado (también en producción)', () => {
    const env = parseEnv({ ...base, NODE_ENV: 'production', FIREBASE_AUTH_EMULATOR_HOST: '' });
    expect(env.FIREBASE_AUTH_EMULATOR_HOST).toBeUndefined();
  });

  it('acepta el emulador en desarrollo con un proyecto demo-*', () => {
    const env = parseEnv({
      ...base,
      NODE_ENV: 'development',
      FIREBASE_AUTH_EMULATOR_HOST: 'firebase-auth-emulator:9099',
    });
    expect(env.FIREBASE_AUTH_EMULATOR_HOST).toBe('firebase-auth-emulator:9099');
  });

  it('se niega a arrancar con el emulador y NODE_ENV=production', () => {
    expect(() =>
      parseEnv({ ...base, NODE_ENV: 'production', FIREBASE_AUTH_EMULATOR_HOST: 'localhost:9099' }),
    ).toThrow(/NODE_ENV=production/);
  });

  it('se niega a arrancar con el emulador y un proyecto real (sin prefijo demo-)', () => {
    expect(() =>
      parseEnv({
        FIREBASE_PROJECT_ID: 'tint-login',
        JWT_SECRET: SECRET,
        NODE_ENV: 'development',
        FIREBASE_AUTH_EMULATOR_HOST: 'localhost:9099',
      }),
    ).toThrow(/demo-/);
  });

  it('producción sin emulador arranca normalmente', () => {
    expect(parseEnv({ FIREBASE_PROJECT_ID: 'tint-login', NODE_ENV: 'production', JWT_SECRET: SECRET }).NODE_ENV).toBe('production');
  });
});

describe('parseEnv: Redis Sentinel (R3, patrón Cluster)', () => {
  it('sin REDIS_SENTINEL_ADDRS el modo Sentinel queda desactivado', () => {
    const env = parseEnv({ ...base });
    expect(env.REDIS_SENTINEL_ADDRS).toBeUndefined();
    expect(env.REDIS_MASTER_NAME).toBe('mymaster');
  });

  it('una cadena vacía en REDIS_SENTINEL_ADDRS cuenta como desactivado', () => {
    expect(parseEnv({ ...base, REDIS_SENTINEL_ADDRS: '' }).REDIS_SENTINEL_ADDRS).toBeUndefined();
  });

  it('acepta una lista de Sentinels con REDIS_MASTER_NAME', () => {
    const env = parseEnv({
      ...base,
      REDIS_SENTINEL_ADDRS: 'sentinel-1:26379, sentinel-2:26379 ,sentinel-3:26379',
      REDIS_MASTER_NAME: 'tint-primary',
    });
    expect(env.REDIS_SENTINEL_ADDRS).toBe('sentinel-1:26379, sentinel-2:26379 ,sentinel-3:26379');
    expect(env.REDIS_MASTER_NAME).toBe('tint-primary');
  });

  it('se niega a arrancar con Sentinels pero REDIS_MASTER_NAME vacío (falla cerrado)', () => {
    expect(() =>
      parseEnv({ ...base, REDIS_SENTINEL_ADDRS: 'sentinel-1:26379', REDIS_MASTER_NAME: '' }),
    ).toThrow(/REDIS_MASTER_NAME/);
  });
});

describe('parseEnv: audiencias por servicio (ADR 0030)', () => {
  it('la audiencia propia de identity-api es tint:api por defecto', () => {
    expect(parseEnv({ ...base }).JWT_AUDIENCE).toBe('tint:api');
  });

  it('JWT_LEGACY_AUDIENCE ya no existe: con valor en el entorno se ignora (cierre de la transición)', () => {
    const parsed = parseEnv({ ...base, JWT_LEGACY_AUDIENCE: 'tint:room' });
    expect(parsed).not.toHaveProperty('JWT_LEGACY_AUDIENCE');
    expect(parsed.JWT_AUDIENCE).toBe('tint:api');
  });

  it('SERVICE_TICKET_TTL_SECONDS vale 600 por defecto y exige un entero positivo', () => {
    expect(parseEnv({ ...base }).SERVICE_TICKET_TTL_SECONDS).toBe(600);
    expect(parseEnv({ ...base, SERVICE_TICKET_TTL_SECONDS: '120' }).SERVICE_TICKET_TTL_SECONDS).toBe(120);
    expect(() => parseEnv({ ...base, SERVICE_TICKET_TTL_SECONDS: '0' })).toThrow();
  });
});

describe('parseEnv: JWT_SECRET falla rápido (escenario 4)', () => {
  it.each(['development', 'test', 'production'])('sin JWT_SECRET no arranca (NODE_ENV=%s)', (nodeEnv) => {
    expect(() => parseEnv({ FIREBASE_PROJECT_ID: 'demo-tint', NODE_ENV: nodeEnv })).toThrow(/JWT_SECRET/);
  });

  it.each([
    ['vacío', ''],
    ['solo espacios', '      '],
    ['de menos de 32 bytes', 'a'.repeat(31)],
    ['el valor de ejemplo', 'dev-secret-change-in-prod'],
    ['con change-in-prod largo', 'x'.repeat(40) + 'CHANGE-IN-PROD'],
    ['con change-me', 'please-Change-Me-xxxxxxxxxxxxxxxxxxxxxxxxxx'],
    ['con changeme', 'CHANGEME-xxxxxxxxxxxxxxxxxxxxxxxxxxabcdef'],
  ])('rechaza un JWT_SECRET %s', (_label, secret) => {
    expect(() => parseEnv({ ...base, JWT_SECRET: secret })).toThrow(/JWT_SECRET/);
  });

  it('el mensaje de error nunca incluye el valor del secreto', () => {
    const secret = 'mi-secreto-change-me-xxxxxxxxxxxxxxxxxxxx';
    try {
      parseEnv({ ...base, JWT_SECRET: secret });
      expect.unreachable();
    } catch (err) {
      expect(String((err as Error).message)).not.toContain(secret);
    }
  });

  it('cuenta bytes, no caracteres', () => {
    // 16 caracteres de 2 bytes = 32 bytes.
    expect(parseEnv({ ...base, JWT_SECRET: 'ñ'.repeat(16) }).JWT_SECRET).toBe('ñ'.repeat(16));
    expect(() => parseEnv({ ...base, JWT_SECRET: 'ñ'.repeat(15) + 'a' })).toThrow(/JWT_SECRET/);
  });

  it('acepta un secreto de 32 bytes o más', () => {
    expect(parseEnv({ ...base, JWT_SECRET: 'a'.repeat(32) }).JWT_SECRET).toBe('a'.repeat(32));
    expect(parseEnv({ ...base }).JWT_SECRET).toBe(SECRET);
  });

  it('JWT_AUDIENCE no puede quedar vacía', () => {
    expect(() => parseEnv({ ...base, JWT_AUDIENCE: '' })).toThrow(/JWT_AUDIENCE/);
    expect(() => parseEnv({ ...base, JWT_AUDIENCE: '   ' })).toThrow(/JWT_AUDIENCE/);
  });
});

describe('loadEnv: arranque', () => {
  it('con un entorno válido devuelve la configuración', () => {
    const exit = vi.fn() as unknown as (code: number) => never;
    expect(loadEnv({ ...base }, { exit, log: vi.fn() }).JWT_SECRET).toBe(SECRET);
    expect(exit).not.toHaveBeenCalled();
  });

  it('con un JWT_SECRET inválido registra el motivo (sin el valor) y sale con código distinto de 0', () => {
    const secret = 'dev-secret-change-in-prod';
    const exit = vi.fn(() => {
      throw new Error('exit');
    }) as unknown as (code: number) => never;
    const log = vi.fn();
    expect(() => loadEnv({ ...base, JWT_SECRET: secret }, { exit, log })).toThrow('exit');
    expect(exit).toHaveBeenCalledWith(1);
    expect(log).toHaveBeenCalledTimes(1);
    const [message, fields] = log.mock.calls[0];
    expect(JSON.stringify([message, fields])).toContain('JWT_SECRET');
    expect(JSON.stringify([message, fields])).not.toContain(secret);
  });
});

describe('parseEnv: TTL acotados (escenario 4)', () => {
  it('SERVICE_TICKET_TTL_SECONDS admite como máximo 3600 s', () => {
    expect(parseEnv({ ...base, SERVICE_TICKET_TTL_SECONDS: '3600' }).SERVICE_TICKET_TTL_SECONDS).toBe(3600);
    expect(() => parseEnv({ ...base, SERVICE_TICKET_TTL_SECONDS: '3601' })).toThrow();
  });

  it('SYNC_TICKET_TTL_SECONDS ya no existe: se ignora', () => {
    expect(parseEnv({ ...base, SYNC_TICKET_TTL_SECONDS: '60' })).not.toHaveProperty('SYNC_TICKET_TTL_SECONDS');
  });

  it('GUEST_TOKEN_TTL_HOURS es un entero positivo de como máximo 24, 4 por defecto', () => {
    expect(parseEnv({ ...base }).GUEST_TOKEN_TTL_HOURS).toBe(4);
    expect(parseEnv({ ...base, GUEST_TOKEN_TTL_HOURS: '24' }).GUEST_TOKEN_TTL_HOURS).toBe(24);
    for (const bad of ['0', '-1', '25', '1.5', 'abc']) {
      expect(() => parseEnv({ ...base, GUEST_TOKEN_TTL_HOURS: bad })).toThrow();
    }
  });
});
