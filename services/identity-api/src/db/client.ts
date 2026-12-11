import pg from 'pg';
import { drizzle } from 'drizzle-orm/node-postgres';
import { env } from '../config/env.js';
import { logger } from '../logging.js';
import { attachPoolErrorHandler } from './poolErrors.js';

const { Pool } = pg;

export const pool = new Pool({
  connectionString: env.DATABASE_URL,
});

// ADR 0035: una conexión ociosa rota en una conmutación no debe tumbar el proceso.
attachPoolErrorHandler(pool, logger);

export const db = drizzle(pool);

/** Lo que aceptan los repositorios para insertar: `db` o la transacción de `db.transaction`. */
export type DbExecutor = Pick<typeof db, 'insert'>;
