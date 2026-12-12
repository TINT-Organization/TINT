import http from 'node:http';
import type { AddressInfo } from 'node:net';
import express from 'express';
import request from 'supertest';
import { afterEach, describe, expect, it, vi } from 'vitest';
import app from '../src/app.js';
import { createShutdown, isDraining, resetDraining } from '../src/lifecycle/shutdown.js';
import { getBreaker, resetBreakers } from '../src/resilience/breakers.js';

const silentLog = () => ({ debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() });

afterEach(() => {
  resetDraining();
  resetBreakers();
  vi.useRealTimers();
});

/** Servidor real con una ruta lenta: lo que haría una petición en curso al llegar SIGTERM. */
async function startSlowServer(delayMs: number) {
  const slow = express();
  slow.get('/slow', (_req, res) => {
    setTimeout(() => res.json({ done: true }), delayMs);
  });
  const server = http.createServer(slow);
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address() as AddressInfo;
  return { server, port };
}

function get(port: number, path: string): Promise<{ status: number; body: string }> {
  return new Promise((resolve, reject) => {
    http
      .get({ host: '127.0.0.1', port, path, agent: false }, (res) => {
        let body = '';
        res.on('data', (chunk) => (body += chunk));
        res.on('end', () => resolve({ status: res.statusCode ?? 0, body }));
      })
      .on('error', reject);
  });
}

describe('cierre ordenado ante SIGTERM (ADR 0038)', () => {
  it('termina la petición en curso, deja de aceptar conexiones, cierra las dependencias y sale con 0', async () => {
    const { server, port } = await startSlowServer(300);
    const order: string[] = [];
    const exit = vi.fn((code: number) => order.push(`exit:${code}`));
    const shutdown = createShutdown({
      server,
      closers: [
        { name: 'postgres', close: async () => void order.push('postgres') },
        { name: 'redis', close: async () => void order.push('redis') },
      ],
      drainDelayMs: 0,
      timeoutMs: 5_000,
      exit,
      log: silentLog(),
    });

    const inFlight = get(port, '/slow');
    await new Promise((resolve) => setTimeout(resolve, 50));
    const done = shutdown('SIGTERM');
    expect(isDraining()).toBe(true);

    // Una conexión nueva se rechaza: Caddy la reintenta en otra réplica (error de conexión).
    await expect(get(port, '/slow')).rejects.toMatchObject({ code: 'ECONNREFUSED' });
    // La que ya estaba en curso termina bien.
    await expect(inFlight).resolves.toEqual({ status: 200, body: '{"done":true}' });

    await done;
    expect(order).toEqual(['postgres', 'redis', 'exit:0']);
  });

  it('si una petición no termina a tiempo corta las conexiones y sale con 1', async () => {
    const { server, port } = await startSlowServer(10_000);
    const exit = vi.fn();
    const log = silentLog();
    const shutdown = createShutdown({ server, closers: [], drainDelayMs: 0, timeoutMs: 200, exit, log });

    const stuck = get(port, '/slow').catch((err) => err);
    await new Promise((resolve) => setTimeout(resolve, 50));
    void shutdown('SIGTERM');
    await new Promise((resolve) => setTimeout(resolve, 400));

    expect(exit).toHaveBeenCalledWith(1);
    expect(log.error).toHaveBeenCalledWith('shutdown: no terminó a tiempo, se cortan las conexiones', { timeout_ms: 200 });
    expect(await stuck).toMatchObject({ code: 'ECONNRESET' });
  });

  it('una dependencia que falla al cerrarse no impide salir', async () => {
    const { server } = await startSlowServer(0);
    const exit = vi.fn();
    const log = silentLog();
    const shutdown = createShutdown({
      server,
      closers: [{ name: 'postgres', close: () => Promise.reject(new Error('pool ya cerrado')) }],
      drainDelayMs: 0,
      timeoutMs: 1_000,
      exit,
      log,
    });
    await shutdown('SIGTERM');
    expect(exit).toHaveBeenCalledWith(0);
    expect(log.warn).toHaveBeenCalledWith('shutdown: no se pudo cerrar una dependencia', {
      dependency: 'postgres',
      error: 'pool ya cerrado',
    });
  });

  it('espera drainDelayMs antes de cerrar el puerto y la segunda señal no repite el cierre', async () => {
    const { server, port } = await startSlowServer(0);
    const exit = vi.fn();
    const log = silentLog();
    const shutdown = createShutdown({ server, closers: [], drainDelayMs: 200, timeoutMs: 2_000, exit, log });

    const done = shutdown('SIGTERM');
    void shutdown('SIGINT');
    expect(log.warn).toHaveBeenCalledWith('shutdown: señal repetida ignorada, el cierre ya está en curso', { signal: 'SIGINT' });
    // Durante la espera sigue aceptando (un registro con chequeo de salud aún no la ha sacado).
    await expect(get(port, '/slow')).resolves.toMatchObject({ status: 200 });
    await done;
    expect(exit).toHaveBeenCalledTimes(1);
    await expect(get(port, '/slow')).rejects.toMatchObject({ code: 'ECONNREFUSED' });
  });
});

describe('healthz durante el cierre y con circuitos abiertos', () => {
  it('responde 503 draining y Connection: close mientras se drena', async () => {
    const shutdown = createShutdown({
      server: { close: vi.fn(), closeIdleConnections: vi.fn(), closeAllConnections: vi.fn() } as any,
      closers: [],
      drainDelayMs: 60_000,
      timeoutMs: 120_000,
      exit: vi.fn(),
      log: silentLog(),
    });
    vi.useFakeTimers();
    void shutdown('SIGTERM');

    for (const path of ['/healthz', '/api/v1/healthz']) {
      const res = await request(app).get(path);
      expect(res.status, path).toBe(503);
      expect(res.body).toEqual({ status: 'draining', service: 'identity-api' });
      expect(res.headers.connection).toBe('close');
    }
    vi.clearAllTimers();
  });

  it('con un circuito abierto sigue sana (200) pero lo informa como degraded', async () => {
    const breaker = getBreaker('redis');
    for (let i = 0; i < 10; i += 1) {
      await breaker.exec(() => Promise.reject(new Error('down'))).catch(() => undefined);
    }
    const res = await request(app).get('/api/v1/healthz');
    expect(res.status).toBe(200);
    expect(res.body).toMatchObject({
      status: 'degraded',
      service: 'identity-api',
      circuits: [expect.objectContaining({ name: 'redis', state: 'open' })],
    });
  });
});
