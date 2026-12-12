import 'dotenv/config';
import app from './app.js';
import { env } from './config/env.js';
import { logger } from './logging.js';
import { isAuthEmulatorEnabled } from './modules/auth/firebaseToken.js';
import { createShutdown } from './lifecycle/shutdown.js';
import { pool } from './db/client.js';
import { closeRedisClient } from './modules/tokens/revocation.js';

if (isAuthEmulatorEnabled()) {
  // ADR 0024: solo desarrollo. Los ID tokens del emulador no llevan firma.
  logger.warn('identity-api: modo Firebase Auth Emulator activo, se aceptan ID tokens sin firma (solo desarrollo)', {
    project: env.FIREBASE_PROJECT_ID,
  });
}

const port = parseInt(env.IDENTITY_API_PORT, 10);
const server = app.listen(port, () => {
  logger.info('identity-api listening', { port });
});

// Cierre ordenado (ADR 0038): drena la réplica y cierra PostgreSQL y Redis antes de salir.
const shutdown = createShutdown({
  server,
  closers: [
    { name: 'postgres', close: () => pool.end() },
    { name: 'redis', close: closeRedisClient },
  ],
  drainDelayMs: env.SHUTDOWN_DRAIN_DELAY_MS,
  timeoutMs: env.SHUTDOWN_TIMEOUT_MS,
  exit: (code) => process.exit(code),
});
for (const signal of ['SIGTERM', 'SIGINT'] as const) {
  process.on(signal, () => void shutdown(signal));
}
