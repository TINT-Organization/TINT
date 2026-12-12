import { afterEach, describe, expect, it, vi } from 'vitest';
import { errorHandler } from '../src/middlewares/error.js';
import { logger } from '../src/logging.js';
import { CircuitBreaker, CircuitOpenError, DependencyTimeoutError } from '../src/resilience/circuitBreaker.js';
import { retryAfterSeconds } from '../src/resilience/http.js';
import { guardMediaStore, type MediaStore } from '../src/modules/media/media.store.js';

function mockResponse() {
  const res: any = { locals: { correlationId: 'c-1' } };
  res.status = vi.fn().mockReturnValue(res);
  res.json = vi.fn().mockReturnValue(res);
  res.set = vi.fn().mockReturnValue(res);
  return res;
}

afterEach(() => vi.restoreAllMocks());

describe('retryAfterSeconds', () => {
  it('redondea hacia arriba lo que falta para la prueba, mínimo 1 s', () => {
    expect(retryAfterSeconds(new CircuitOpenError('redis', 4_200))).toBe(5);
    expect(retryAfterSeconds(new CircuitOpenError('redis', 0))).toBe(1);
    expect(retryAfterSeconds(new Error('x'))).toBe(1);
  });
});

describe('errorHandler · dependencias (ADR 0038)', () => {
  it('un circuito abierto que llega al manejador es 503 con Retry-After, no 500', () => {
    const debug = vi.spyOn(logger, 'debug').mockImplementation(() => {});
    const res = mockResponse();
    errorHandler(new CircuitOpenError('minio', 3_000) as any, {} as any, res, vi.fn());
    expect(res.status).toHaveBeenCalledWith(503);
    expect(res.set).toHaveBeenCalledWith('Retry-After', '3');
    expect(res.json).toHaveBeenCalledWith({ error: 'Service unavailable' });
    expect(debug).toHaveBeenCalledWith(
      'dependency_unavailable',
      expect.objectContaining({ dependency: 'minio', correlation_id: 'c-1' }),
    );
  });

  it('un timeout de la dependencia también es 503, y ese sí es warn', () => {
    const warn = vi.spyOn(logger, 'warn').mockImplementation(() => {});
    const res = mockResponse();
    errorHandler(new DependencyTimeoutError('redis', 1_000, 5_000) as any, {} as any, res, vi.fn());
    expect(res.status).toHaveBeenCalledWith(503);
    expect(warn).toHaveBeenCalledWith('dependency_unavailable', expect.objectContaining({ dependency: 'redis' }));
  });

  it('cualquier otro error sigue siendo 500 sin detalle', () => {
    vi.spyOn(logger, 'error').mockImplementation(() => {});
    const res = mockResponse();
    errorHandler(new Error('pg: relation does not exist') as any, {} as any, res, vi.fn());
    expect(res.status).toHaveBeenCalledWith(500);
    expect(res.json).toHaveBeenCalledWith({ error: 'Internal error' });
  });
});

describe('guardMediaStore (cortacircuitos de MinIO)', () => {
  const breaker = () =>
    new CircuitBreaker({
      name: 'minio',
      failureThreshold: 2,
      openMs: 5_000,
      callTimeoutMs: 0,
      log: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() },
    });

  it('un objeto inexistente (stat → null) no cuenta como fallo', async () => {
    const inner: MediaStore = { stat: vi.fn(async () => null), remove: vi.fn() };
    const cb = breaker();
    const store = guardMediaStore(inner, cb);
    for (let i = 0; i < 3; i += 1) await expect(store.stat('k')).resolves.toBeNull();
    expect(cb.snapshot().state).toBe('closed');
  });

  it('con MinIO caído abre el circuito y deja de llamarlo', async () => {
    const inner: MediaStore = {
      stat: vi.fn(async () => {
        throw new Error('ECONNREFUSED');
      }),
      remove: vi.fn(async () => undefined),
    };
    const store = guardMediaStore(inner, breaker());
    await expect(store.stat('k')).rejects.toThrow('ECONNREFUSED');
    await expect(store.stat('k')).rejects.toThrow('ECONNREFUSED');
    await expect(store.remove('k')).rejects.toBeInstanceOf(CircuitOpenError);
    expect(inner.stat).toHaveBeenCalledTimes(2);
    expect(inner.remove).not.toHaveBeenCalled();
  });
});
