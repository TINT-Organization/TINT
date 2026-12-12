import type { Logger } from '../logging.js';

interface ErrorEmitter {
  on(event: 'error', listener: (err: Error & { code?: string }) => void): unknown;
}

/**
 * node-postgres emite 'error' cuando muere una conexión ociosa del pool (p. ej. pg-router corta
 * las sesiones al primario viejo en una conmutación del Hot Spare, ADR 0035). Sin un listener,
 * Node lo trata como error no manejado y el proceso se cae. El pool ya descartó esa conexión y
 * abre otra en la siguiente consulta: basta con registrarlo. Nunca se registra la cadena de
 * conexión ni datos de la consulta.
 */
export function attachPoolErrorHandler(pool: ErrorEmitter, logger: Logger): void {
  pool.on('error', (err) => {
    logger.warn('postgres: conexión ociosa perdida; el pool abrirá otra', {
      code: err.code,
      detail: err.message,
    });
  });
}
