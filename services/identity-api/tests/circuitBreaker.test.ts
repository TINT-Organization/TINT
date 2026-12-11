import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  CircuitBreaker,
  CircuitOpenError,
  DependencyTimeoutError,
  isDependencyUnavailable,
} from '../src/resilience/circuitBreaker.js';
import type { Logger } from '../src/logging.js';

function silentLog(): Logger & { warn: ReturnType<typeof vi.fn>; info: ReturnType<typeof vi.fn> } {
  return { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() } as any;
}

function breaker(overrides: Partial<ConstructorParameters<typeof CircuitBreaker>[0]> = {}) {
  let clock = 1_000;
  const log = silentLog();
  const cb = new CircuitBreaker({
    name: 'redis',
    failureThreshold: 3,
    openMs: 5_000,
    callTimeoutMs: 0,
    now: () => clock,
    log,
    ...overrides,
  });
  return { cb, log, advance: (ms: number) => (clock += ms) };
}

const fail = () => Promise.reject(new Error('ECONNREFUSED'));
const ok = () => Promise.resolve('ok');

async function failTimes(cb: CircuitBreaker, n: number) {
  for (let i = 0; i < n; i += 1) await expect(cb.exec(fail)).rejects.toThrow('ECONNREFUSED');
}

afterEach(() => {
  vi.useRealTimers();
});

describe('CircuitBreaker', () => {
  it('deja pasar las llamadas y devuelve su resultado mientras está cerrado', async () => {
    const { cb } = breaker();
    await expect(cb.exec(ok)).resolves.toBe('ok');
    expect(cb.snapshot()).toMatchObject({ state: 'closed', consecutiveFailures: 0, retryAfterMs: 0 });
  });

  it('se abre con failureThreshold fallos seguidos y rechaza sin llamar', async () => {
    const { cb, log } = breaker();
    await failTimes(cb, 3);
    expect(cb.snapshot()).toMatchObject({ state: 'open', consecutiveFailures: 3, retryAfterMs: 5_000 });
    expect(log.warn).toHaveBeenCalledWith(
      'circuit: abierto, se rechaza sin llamar',
      expect.objectContaining({ dependency: 'redis', from: 'closed', to: 'open', error: 'ECONNREFUSED' }),
    );

    const call = vi.fn(ok);
    const rejection = cb.exec(call);
    await expect(rejection).rejects.toBeInstanceOf(CircuitOpenError);
    await expect(rejection).rejects.toMatchObject({ dependency: 'redis', retryAfterMs: 5_000 });
    expect(call).not.toHaveBeenCalled();
  });

  it('un éxito reinicia la cuenta: los fallos deben ser seguidos', async () => {
    const { cb } = breaker();
    await failTimes(cb, 2);
    await cb.exec(ok);
    await failTimes(cb, 2);
    expect(cb.snapshot().state).toBe('closed');
  });

  it('pasado openMs deja salir una sola llamada de prueba y se cierra si funciona', async () => {
    const { cb, advance, log } = breaker();
    await failTimes(cb, 3);
    advance(4_999);
    await expect(cb.exec(ok)).rejects.toBeInstanceOf(CircuitOpenError);
    advance(1);
    expect(cb.snapshot().state).toBe('half_open');

    let release!: (v: string) => void;
    const probe = cb.exec(() => new Promise<string>((resolve) => (release = resolve)));
    // Mientras la prueba está en curso, las demás se rechazan.
    await expect(cb.exec(ok)).rejects.toBeInstanceOf(CircuitOpenError);
    release('ok');
    await expect(probe).resolves.toBe('ok');
    expect(cb.snapshot()).toMatchObject({ state: 'closed', consecutiveFailures: 0 });
    expect(log.info).toHaveBeenCalledWith('circuit: cerrado', expect.objectContaining({ from: 'half_open' }));
  });

  it('si la llamada de prueba falla vuelve a abrirse otros openMs', async () => {
    const { cb, advance } = breaker();
    await failTimes(cb, 3);
    advance(5_000);
    await failTimes(cb, 1);
    expect(cb.snapshot()).toMatchObject({ state: 'open', retryAfterMs: 5_000 });
  });

  it('los fallos de llamadas que salieron antes de abrirse no alargan el plazo', async () => {
    const { cb, advance } = breaker();
    const rejects: Array<(e: Error) => void> = [];
    const pending = [0, 1, 2, 3].map(() => cb.exec(() => new Promise((_, reject) => rejects.push(reject))));
    await Promise.resolve();
    rejects[0](new Error('x'));
    rejects[1](new Error('x'));
    rejects[2](new Error('x'));
    await Promise.allSettled(pending.slice(0, 3));
    expect(cb.snapshot().state).toBe('open');
    advance(4_000);
    rejects[3](new Error('x'));
    await Promise.allSettled(pending);
    expect(cb.snapshot().retryAfterMs).toBe(1_000);
  });

  it('un error de negocio no cuenta como fallo y cierra la prueba', async () => {
    class NotFound extends Error {}
    const { cb, advance } = breaker({ isFailure: (err) => !(err instanceof NotFound) });
    await failTimes(cb, 2);
    await expect(cb.exec(() => Promise.reject(new NotFound('404')))).rejects.toBeInstanceOf(NotFound);
    expect(cb.snapshot().consecutiveFailures).toBe(0);

    await failTimes(cb, 3);
    advance(5_000);
    await expect(cb.exec(() => Promise.reject(new NotFound('404')))).rejects.toBeInstanceOf(NotFound);
    expect(cb.snapshot().state).toBe('closed');
  });

  it('una llamada colgada falla por timeout y cuenta, aunque isFailure diga lo contrario', async () => {
    vi.useFakeTimers();
    const { cb } = breaker({ callTimeoutMs: 200, failureThreshold: 1, isFailure: () => false });
    const hung = cb.exec(() => new Promise(() => undefined));
    const assertion = expect(hung).rejects.toBeInstanceOf(DependencyTimeoutError);
    await vi.advanceTimersByTimeAsync(200);
    await assertion;
    expect(cb.snapshot().state).toBe('open');
  });

  it('convierte un throw síncrono en rechazo', async () => {
    const { cb } = breaker({ callTimeoutMs: 100 });
    await expect(
      cb.exec(() => {
        throw new Error('sync');
      }),
    ).rejects.toThrow('sync');
    expect(cb.snapshot().consecutiveFailures).toBe(1);
  });

  it('reset lo devuelve a cerrado', async () => {
    const { cb } = breaker();
    await failTimes(cb, 3);
    cb.reset();
    await expect(cb.exec(ok)).resolves.toBe('ok');
  });

  it('isDependencyUnavailable reconoce los errores del circuito', () => {
    expect(isDependencyUnavailable(new CircuitOpenError('redis', 1))).toBe(true);
    expect(isDependencyUnavailable(new DependencyTimeoutError('redis', 1, 1))).toBe(true);
    expect(isDependencyUnavailable(new Error('x'))).toBe(false);
  });

  it('rechaza una configuración inválida', () => {
    expect(() => breaker({ failureThreshold: 0 })).toThrow('failureThreshold');
    expect(() => breaker({ openMs: 0 })).toThrow('openMs');
  });
});
