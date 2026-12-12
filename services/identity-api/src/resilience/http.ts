import type { Response } from 'express';
import { isDependencyUnavailable } from './circuitBreaker.js';

/** Segundos de `Retry-After` cuando no se sabe cuánto falta (dependencia que falló sin circuito abierto). */
const DEFAULT_RETRY_AFTER_SECONDS = 1;

/** `Retry-After` en segundos enteros (mínimo 1) a partir del error de una dependencia. */
export function retryAfterSeconds(err: unknown) {
  if (isDependencyUnavailable(err)) return Math.max(1, Math.ceil(err.retryAfterMs / 1000));
  return DEFAULT_RETRY_AFTER_SECONDS;
}

/**
 * 503 de una dependencia caída (ADR 0038): el cliente sabe que es temporal y cuándo reintentar.
 * Nunca 401: un fallo de Redis no significa que el token sea inválido.
 */
export function serviceUnavailable(res: Response, err: unknown, body: Record<string, unknown> = { error: 'Service unavailable' }) {
  return res.set('Retry-After', String(retryAfterSeconds(err))).status(503).json(body);
}
