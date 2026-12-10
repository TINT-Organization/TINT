/**
 * Cortacircuitos (Circuit Breaker, escenario R4 del Prototipo 4, ADR 0038).
 *
 * Envuelve las llamadas salientes a una dependencia (Redis, MinIO, otro servicio):
 *
 * - **Cerrado**: las llamadas pasan. Cada llamada tiene un tiempo máximo (`callTimeoutMs`); un
 *   fallo o un timeout cuenta. Con `failureThreshold` fallos seguidos el circuito se abre.
 * - **Abierto**: durante `openMs` ninguna llamada sale; se rechaza al instante con
 *   `CircuitOpenError` (la ruta responde 503 con `Retry-After`). Así una dependencia caída o
 *   colgada no acumula peticiones esperando ni agota conexiones de las réplicas.
 * - **Semiabierto**: pasado `openMs`, una sola llamada de prueba sale. Si funciona, el circuito
 *   se cierra; si falla, vuelve a abrirse otros `openMs`. Las demás se rechazan mientras tanto.
 *
 * Los errores "de negocio" (un 404 de S3, un 4xx de otro servicio) no son fallos de la
 * dependencia: `isFailure` decide qué cuenta.
 */
import { logger, type Logger } from '../logging.js';

export type CircuitState = 'closed' | 'open' | 'half_open';

/** La dependencia no está disponible: las rutas lo convierten en 503 con `Retry-After`. */
export class DependencyUnavailableError extends Error {
  readonly dependency: string;
  readonly retryAfterMs: number;

  constructor(dependency: string, message: string, retryAfterMs: number) {
    super(message);
    this.name = 'DependencyUnavailableError';
    this.dependency = dependency;
    this.retryAfterMs = retryAfterMs;
  }
}

/** Circuito abierto: la llamada ni siquiera salió. */
export class CircuitOpenError extends DependencyUnavailableError {
  constructor(dependency: string, retryAfterMs: number) {
    super(dependency, `${dependency}: circuito abierto`, retryAfterMs);
    this.name = 'CircuitOpenError';
  }
}

/** La llamada superó `callTimeoutMs`. Cuenta como fallo. */
export class DependencyTimeoutError extends DependencyUnavailableError {
  constructor(dependency: string, timeoutMs: number, retryAfterMs: number) {
    super(dependency, `${dependency}: sin respuesta en ${timeoutMs} ms`, retryAfterMs);
    this.name = 'DependencyTimeoutError';
  }
}

export function isDependencyUnavailable(err: unknown): err is DependencyUnavailableError {
  return err instanceof DependencyUnavailableError;
}

export interface CircuitBreakerOptions {
  /** Nombre de la dependencia (aparece en logs y en `/healthz`). */
  name: string;
  /** Fallos seguidos que abren el circuito. */
  failureThreshold: number;
  /** Cuánto tiempo queda abierto antes de dejar pasar una llamada de prueba. */
  openMs: number;
  /** Tiempo máximo de una llamada (0 = sin límite propio). */
  callTimeoutMs: number;
  /** Qué errores cuentan como fallo de la dependencia (por defecto, todos). */
  isFailure?: (err: unknown) => boolean;
  now?: () => number;
  log?: Logger;
}

export interface CircuitSnapshot {
  name: string;
  state: CircuitState;
  consecutiveFailures: number;
  /** Milisegundos hasta la próxima llamada de prueba (0 si no está abierto). */
  retryAfterMs: number;
}

export class CircuitBreaker {
  readonly name: string;
  private readonly failureThreshold: number;
  private readonly openMs: number;
  private readonly callTimeoutMs: number;
  private readonly isFailure: (err: unknown) => boolean;
  private readonly now: () => number;
  private readonly log: Logger;

  private state: CircuitState = 'closed';
  private consecutiveFailures = 0;
  private openedAt = 0;
  private probeInFlight = false;

  constructor(options: CircuitBreakerOptions) {
    if (options.failureThreshold < 1) throw new Error('failureThreshold debe ser >= 1');
    if (options.openMs <= 0) throw new Error('openMs debe ser > 0');
    this.name = options.name;
    this.failureThreshold = options.failureThreshold;
    this.openMs = options.openMs;
    this.callTimeoutMs = options.callTimeoutMs;
    this.isFailure = options.isFailure ?? (() => true);
    this.now = options.now ?? Date.now;
    this.log = options.log ?? logger;
  }

  /** Estado actual (un circuito abierto cuyo plazo venció se informa como semiabierto). */
  snapshot(): CircuitSnapshot {
    const state = this.state === 'open' && this.remainingOpenMs() === 0 ? 'half_open' : this.state;
    return {
      name: this.name,
      state,
      consecutiveFailures: this.consecutiveFailures,
      retryAfterMs: this.state === 'open' ? this.remainingOpenMs() : 0,
    };
  }

  /** Vuelve a cerrado sin registrar nada (pruebas, o al cambiar de cliente). */
  reset() {
    this.state = 'closed';
    this.consecutiveFailures = 0;
    this.openedAt = 0;
    this.probeInFlight = false;
  }

  async exec<T>(fn: () => Promise<T>): Promise<T> {
    this.admit();
    const isProbe = this.state === 'half_open';
    if (isProbe) this.probeInFlight = true;
    try {
      const result = await this.withTimeout(fn);
      this.onSuccess();
      return result;
    } catch (err) {
      if (err instanceof DependencyTimeoutError || this.isFailure(err)) {
        this.onFailure(err);
      } else {
        // Error de negocio: la dependencia respondió, así que está viva.
        this.onSuccess();
      }
      throw err;
    } finally {
      if (isProbe) this.probeInFlight = false;
    }
  }

  private remainingOpenMs() {
    return Math.max(0, this.openedAt + this.openMs - this.now());
  }

  /** Decide si la llamada sale; si no, lanza `CircuitOpenError`. */
  private admit() {
    if (this.state === 'closed') return;
    if (this.state === 'open') {
      const remaining = this.remainingOpenMs();
      if (remaining > 0) throw new CircuitOpenError(this.name, remaining);
      this.transition('half_open');
    }
    // Semiabierto: una sola llamada de prueba a la vez.
    if (this.probeInFlight) throw new CircuitOpenError(this.name, this.openMs);
  }

  private withTimeout<T>(fn: () => Promise<T>): Promise<T> {
    if (this.callTimeoutMs <= 0) return fn();
    return new Promise<T>((resolve, reject) => {
      const timer = setTimeout(
        () => reject(new DependencyTimeoutError(this.name, this.callTimeoutMs, this.openMs)),
        this.callTimeoutMs,
      );
      // fn puede lanzar de forma síncrona: Promise.resolve().then lo convierte en rechazo.
      Promise.resolve()
        .then(fn)
        .then(
          (value) => {
            clearTimeout(timer);
            resolve(value);
          },
          (err) => {
            clearTimeout(timer);
            reject(err);
          },
        );
    });
  }

  private onSuccess() {
    this.consecutiveFailures = 0;
    if (this.state !== 'closed') this.transition('closed');
  }

  private onFailure(err: unknown) {
    this.consecutiveFailures += 1;
    // Si ya está abierto (llamadas que salieron antes de abrirse y fallan ahora) no se alarga el plazo.
    if (this.state === 'open') return;
    if (this.state === 'half_open' || this.consecutiveFailures >= this.failureThreshold) {
      this.openedAt = this.now();
      this.transition('open', err);
    }
  }

  private transition(next: CircuitState, cause?: unknown) {
    const previous = this.state;
    this.state = next;
    const fields = {
      dependency: this.name,
      from: previous,
      to: next,
      consecutive_failures: this.consecutiveFailures,
      ...(cause ? { error: (cause as Error)?.message ?? String(cause) } : {}),
    };
    if (next === 'open') this.log.warn('circuit: abierto, se rechaza sin llamar', fields);
    else this.log.info(`circuit: ${next === 'closed' ? 'cerrado' : 'semiabierto'}`, fields);
  }
}
