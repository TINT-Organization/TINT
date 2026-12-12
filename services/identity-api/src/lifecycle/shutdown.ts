/**
 * Cierre ordenado de identity-api ante SIGTERM (ADR 0038, pendiente de ADR 0032).
 *
 * `docker stop` manda SIGTERM y, si el proceso no termina en `stop_grace_period`, SIGKILL. Sin este
 * manejo Node moría al instante: las peticiones en curso se cortaban y Caddy tenía que reintentarlas
 * en otra réplica (o el cliente veía un 502/503). Ahora:
 *
 * 1. `/healthz` pasa a 503 (`draining`) y cada respuesta lleva `Connection: close`, para que el
 *    proxy no reutilice conexiones de una réplica que se va.
 * 2. Tras `drainDelayMs` (tiempo para que un registro con chequeo de salud la saque de rotación;
 *    0 con el DNS de Docker) deja de aceptar conexiones: Caddy recibe un error de conexión y
 *    reintenta en otra réplica, que es un reintento seguro.
 * 3. Espera a que terminen las peticiones en curso, cierra las conexiones ociosas y luego PostgreSQL
 *    y Redis.
 * 4. Si algo se cuelga, a los `timeoutMs` corta todo y sale con código 1 (antes del SIGKILL).
 */
import type { Server } from 'node:http';
import { logger, type Logger } from '../logging.js';

let draining = false;

/** true desde que llegó la señal de cierre. */
export function isDraining() {
  return draining;
}

/** Pruebas: vuelve al estado normal. */
export function resetDraining() {
  draining = false;
}

export interface Closer {
  name: string;
  close: () => Promise<unknown> | unknown;
}

export interface ShutdownOptions {
  server: Pick<Server, 'close' | 'closeIdleConnections' | 'closeAllConnections'>;
  closers: Closer[];
  drainDelayMs: number;
  timeoutMs: number;
  exit: (code: number) => void;
  log?: Logger;
  /** Cada cuánto se cierran las conexiones que quedaron ociosas mientras se drena. */
  idleSweepMs?: number;
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/** Devuelve la función que se registra para SIGTERM/SIGINT. Solo actúa la primera vez. */
export function createShutdown(options: ShutdownOptions) {
  const { server, closers, drainDelayMs, timeoutMs, exit, log = logger, idleSweepMs = 250 } = options;
  let started = false;

  return async function shutdown(signal: string) {
    if (started) {
      log.warn('shutdown: señal repetida ignorada, el cierre ya está en curso', { signal });
      return;
    }
    started = true;
    draining = true;
    const startedAt = Date.now();
    log.info('shutdown: señal recibida, se drena la réplica', { signal, drain_delay_ms: drainDelayMs, timeout_ms: timeoutMs });

    const hardStop = setTimeout(() => {
      log.error('shutdown: no terminó a tiempo, se cortan las conexiones', { timeout_ms: timeoutMs });
      server.closeAllConnections();
      exit(1);
    }, timeoutMs);
    let sweep: ReturnType<typeof setInterval> | undefined;

    try {
      if (drainDelayMs > 0) await sleep(drainDelayMs);

      const closed = new Promise<void>((resolve) => {
        server.close((err) => {
          if (err) log.warn('shutdown: el servidor ya estaba cerrado', { error: err.message });
          resolve();
        });
      });
      // Las conexiones keep-alive ociosas no tienen petición en curso: se cierran ya, y otra vez
      // cada `idleSweepMs` (una conexión queda ociosa en cuanto su última respuesta termina).
      server.closeIdleConnections();
      sweep = setInterval(() => server.closeIdleConnections(), idleSweepMs);
      await closed;
      clearInterval(sweep);

      for (const closer of closers) {
        try {
          await closer.close();
        } catch (err) {
          log.warn('shutdown: no se pudo cerrar una dependencia', { dependency: closer.name, error: (err as Error)?.message });
        }
      }
      clearTimeout(hardStop);
      log.info('shutdown: réplica cerrada', { duration_ms: Date.now() - startedAt });
      exit(0);
    } catch (err) {
      if (sweep) clearInterval(sweep);
      clearTimeout(hardStop);
      log.error('shutdown: error durante el cierre', { error: (err as Error)?.message });
      exit(1);
    }
  };
}
