import { Request, Response, NextFunction } from 'express';
import { logger } from '../logging.js';
import { CircuitOpenError, isDependencyUnavailable } from '../resilience/circuitBreaker.js';
import { serviceUnavailable } from '../resilience/http.js';

type HttpError = Error & { status?: number; statusCode?: number; expose?: boolean };

/**
 * Último manejador: el detalle de los errores internos (Postgres, Redis, S3…) se
 * registra en el servidor y nunca llega al cliente. Solo se respetan los 4xx que
 * express marca como expuestos (p. ej. JSON mal formado o cuerpo demasiado grande).
 */
export function errorHandler(err: HttpError, req: Request, res: Response, next: NextFunction) {
  const status = err.status ?? err.statusCode;
  const correlationId = res.locals?.correlationId;
  if (err.expose && status && status >= 400 && status < 500) {
    return res.status(status).json({ error: err.message });
  }
  // Dependencia caída o con el circuito abierto (ADR 0038): 503 temporal con Retry-After, no 500.
  if (isDependencyUnavailable(err)) {
    // Circuito abierto: debug (la apertura ya se registró); un timeout real sí es warn.
    const log = err instanceof CircuitOpenError ? logger.debug : logger.warn;
    log('dependency_unavailable', {
      correlation_id: correlationId,
      dependency: err.dependency,
      error: err.message,
    });
    return serviceUnavailable(res, err);
  }
  logger.error('unhandled_error', {
    correlation_id: correlationId,
    error: err.stack ?? err.message,
  });
  res.status(500).json({ error: 'Internal error' });
}
