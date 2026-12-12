import { EventEmitter } from 'node:events';
import { describe, expect, it, vi } from 'vitest';
import { attachPoolErrorHandler } from '../src/db/poolErrors.js';

// Escenario R1 (ADR 0035): en una conmutación del Hot Spare, pg-router corta las conexiones al
// primario viejo. Sin un listener de 'error', node-postgres emite el error de una conexión ociosa
// como evento no manejado y el proceso se cae.
describe('attachPoolErrorHandler', () => {
  it('registra el error de una conexión ociosa sin tumbar el proceso', () => {
    const pool = new EventEmitter();
    const logger = { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() };
    attachPoolErrorHandler(pool, logger);

    const err = Object.assign(new Error('terminating connection due to administrator command'), {
      code: '57P01',
    });
    expect(() => pool.emit('error', err)).not.toThrow();
    expect(logger.warn).toHaveBeenCalledWith('postgres: conexión ociosa perdida; el pool abrirá otra', {
      code: '57P01',
      detail: 'terminating connection due to administrator command',
    });
  });

  it('sin el handler, el mismo evento lanza (por qué hace falta)', () => {
    const pool = new EventEmitter();
    expect(() => pool.emit('error', new Error('x'))).toThrow('x');
  });

  it('el pool real de la app tiene el handler', async () => {
    const { pool } = await import('../src/db/client.js');
    expect(pool.listenerCount('error')).toBeGreaterThan(0);
  });
});
