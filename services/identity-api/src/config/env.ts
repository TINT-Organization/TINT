import { z } from 'zod';
import { LOG_LEVELS, logger } from '../logging.js';

/** Longitud mínima de `JWT_SECRET` en bytes (HS256: al menos el tamaño del hash). */
export const MIN_JWT_SECRET_BYTES = 32;
/** Tope de la vida de los tickets HS256 por servicio, en segundos. */
export const MAX_TICKET_TTL_SECONDS = 3600;
/** Fragmentos de los secretos de ejemplo: con uno de ellos, el proceso no arranca. */
const PLACEHOLDER_SECRET = /change-in-prod|change-me|changeme/i;

/**
 * Motivo por el que `JWT_SECRET` no sirve, o `null` si es válido. Nunca incluye el valor.
 */
export function jwtSecretProblem(raw: string | undefined): string | null {
  const secret = (raw ?? '').trim();
  if (secret === '') return 'JWT_SECRET es obligatorio (genera uno con `openssl rand -hex 32`)';
  if (Buffer.byteLength(secret, 'utf8') < MIN_JWT_SECRET_BYTES) {
    return `JWT_SECRET debe tener al menos ${MIN_JWT_SECRET_BYTES} bytes`;
  }
  if (PLACEHOLDER_SECRET.test(secret)) return 'JWT_SECRET es un valor de ejemplo: genera uno con `openssl rand -hex 32`';
  return null;
}

const envSchema = z.object({
  IDENTITY_API_PORT: z.string().default('8081'),
  // Nivel de los logs JSON (ADR 0021). Un valor inválido impide el arranque.
  LOG_LEVEL: z.preprocess(
    (v) => (typeof v === 'string' ? v.toLowerCase() : v),
    z.enum(LOG_LEVELS).default('info'),
  ),
  SYNC_CORE_URL: z.string().url().default('http://localhost:8083'),
  SOCIAL_CORE_URL: z.string().url().default('http://localhost:8082'),
  ANALYTICS_URL: z.string().url().default('http://localhost:8084'),
  // stream-core: alta y baja de las salas live en POST /events/start (ADR 0019).
  STREAM_CORE_URL: z.string().url().default('http://localhost:8086'),
  // Secreto de las llamadas internas (X-Internal-Token). Sin él, /internal/rooms/* responde 503.
  INTERNAL_API_SECRET: z.preprocess((v) => (v === '' ? undefined : v), z.string().optional()),
  NODE_ENV: z.enum(['development', 'test', 'production']).default('development'),
  AUTH_PROVIDER: z.enum(['firebase']).default('firebase'),
  JWT_ISSUER: z.string().default('tint-identity'),
  // Audiencia propia de identity-api (REST y guest token). Cada servicio tiene la suya (ADR 0030).
  JWT_AUDIENCE: z.string().trim().min(1, 'JWT_AUDIENCE no puede estar vacía').default('tint:api'),
  // Sin valor por defecto (escenario 4): vacío, corto o de ejemplo impide el arranque en todo NODE_ENV.
  JWT_SECRET: z.string({ required_error: 'JWT_SECRET es obligatorio (genera uno con `openssl rand -hex 32`)' }).superRefine(
    (value, ctx) => {
      const problem = jwtSecretProblem(value);
      if (problem) ctx.addIssue({ code: z.ZodIssueCode.custom, message: problem });
    },
  ),
  // Vida del guest token: entero positivo de como máximo 24 h (escenario 4).
  GUEST_TOKEN_TTL_HOURS: z.coerce.number().int().positive().max(24).default(4),
  INVITATION_DEFAULT_TTL_HOURS: z.string().default('24'),
  // Vida de los tickets por servicio de POST /rooms/:id/tickets/:service (ADR 0030, escenario 4):
  // como máximo 1 h.
  SERVICE_TICKET_TTL_SECONDS: z.coerce.number().int().positive().max(MAX_TICKET_TTL_SECONDS).default(600),
  DATABASE_URL: z.string().default('postgres://tint:tint@localhost:5432/tint'),
  REDIS_URL: z.string().default('redis://localhost:6379'),
  // Lista de Sentinels host:puerto separados por coma (R3, patrón Cluster). Con valor,
  // el cliente descubre el primario por los Sentinels; vacía = una sola instancia.
  REDIS_SENTINEL_ADDRS: z.preprocess((v) => (v === '' ? undefined : v), z.string().optional()),
  // Nombre del primario vigilado por los Sentinels; obligatorio en modo Sentinel.
  REDIS_MASTER_NAME: z.string().trim().default('mymaster'),
  // MinIO / S3: firmado de URLs GET para reproducir el vídeo de la sala.
  MINIO_ENDPOINT: z.string().url().default('http://localhost:9000'),
  // Host que ve el navegador (la firma SigV4 incluye el host). Por defecto = MINIO_ENDPOINT.
  MINIO_PUBLIC_ENDPOINT: z.preprocess((v) => (v === '' ? undefined : v), z.string().url().optional()),
  MINIO_ACCESS_KEY: z.string().default('tintadmin'),
  MINIO_SECRET_KEY: z.string().default('tintadmin123'),
  MINIO_BUCKET: z.string().default('tint-media'),
  MINIO_REGION: z.string().default('us-east-1'),
  PLAYBACK_URL_TTL_SECONDS: z.coerce.number().int().positive().default(3600),
  // Subida directa navegador → MinIO con URL PUT firmada.
  UPLOAD_URL_TTL_SECONDS: z.coerce.number().int().positive().default(900),
  MAX_UPLOAD_BYTES: z.coerce.number().int().positive().default(2 * 1024 * 1024 * 1024),
  // Cortacircuitos de las dependencias (ADR 0038): fallos seguidos que lo abren, cuánto queda
  // abierto y tiempo máximo de cada llamada a Redis, a MinIO y a los demás servicios.
  CIRCUIT_FAILURE_THRESHOLD: z.coerce.number().int().positive().default(5),
  CIRCUIT_OPEN_MS: z.coerce.number().int().positive().default(5000),
  REDIS_CALL_TIMEOUT_MS: z.coerce.number().int().positive().default(1000),
  MINIO_CALL_TIMEOUT_MS: z.coerce.number().int().positive().default(3000),
  SERVICE_CALL_TIMEOUT_MS: z.coerce.number().int().positive().default(5000),
  // Cierre ordenado ante SIGTERM (ADR 0038). DRAIN_DELAY: cuánto sigue aceptando conexiones con
  // /healthz en 503 antes de cerrar el puerto; solo sirve si un registro con chequeo de salud (R2)
  // la saca de rotación. Con el DNS de Docker, 0: Caddy reintenta en otra réplica el error de
  // conexión. DRAIN_DELAY + TIMEOUT debe ser menor que stop_grace_period de Compose.
  SHUTDOWN_DRAIN_DELAY_MS: z.coerce.number().int().nonnegative().default(0),
  SHUTDOWN_TIMEOUT_MS: z.coerce.number().int().positive().default(8000),
  FIREBASE_PROJECT_ID: z.string().min(1, 'FIREBASE_PROJECT_ID es obligatorio'),
  // Solo desarrollo (ADR 0024): con valor, se aceptan los ID tokens sin firma (`alg: none`)
  // del Firebase Auth Emulator. Vacío = desactivado.
  FIREBASE_AUTH_EMULATOR_HOST: z.preprocess((v) => (v === '' ? undefined : v), z.string().optional()),
});

/** Prefijo de los proyectos de demostración de Firebase: el emulador no llama a Google. */
export const DEMO_PROJECT_PREFIX = 'demo-';

/**
 * Valida el entorno. Falla cerrado: el modo emulador (tokens sin firma) impide el arranque
 * con `NODE_ENV=production` o con un proyecto real (sin el prefijo `demo-`).
 */
export function parseEnv(source: Record<string, string | undefined>) {
  return envSchema
    .superRefine((value, ctx) => {
      if (value.REDIS_SENTINEL_ADDRS && value.REDIS_MASTER_NAME === '') {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ['REDIS_MASTER_NAME'],
          message: 'REDIS_MASTER_NAME es obligatorio en modo Sentinel (REDIS_SENTINEL_ADDRS definido)',
        });
      }
      if (!value.FIREBASE_AUTH_EMULATOR_HOST) return;
      if (value.NODE_ENV === 'production') {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ['FIREBASE_AUTH_EMULATOR_HOST'],
          message: 'FIREBASE_AUTH_EMULATOR_HOST no se permite con NODE_ENV=production',
        });
      }
      if (!value.FIREBASE_PROJECT_ID.startsWith(DEMO_PROJECT_PREFIX)) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ['FIREBASE_PROJECT_ID'],
          message: `Con FIREBASE_AUTH_EMULATOR_HOST, FIREBASE_PROJECT_ID debe empezar por "${DEMO_PROJECT_PREFIX}"`,
        });
      }
    })
    .parse(source);
}

export type Env = ReturnType<typeof parseEnv>;

interface LoadEnvDeps {
  exit: (code: number) => never;
  log: (message: string, fields: Record<string, unknown>) => void;
}

/**
 * Valida el entorno al arrancar. Falla rápido: con una configuración inválida registra el motivo
 * (variable y mensaje, nunca el valor) y termina el proceso con código 1.
 */
export function loadEnv(
  source: Record<string, string | undefined>,
  deps: LoadEnvDeps = {
    exit: (code) => process.exit(code),
    log: (message, fields) => logger.error(message, fields),
  },
): Env {
  try {
    return parseEnv(source);
  } catch (err) {
    const issues =
      err instanceof z.ZodError
        ? err.issues.map((issue) => ({ variable: issue.path.join('.'), reason: issue.message }))
        : [{ variable: 'unknown', reason: (err as Error)?.message ?? String(err) }];
    deps.log('identity-api: configuración inválida, no arranca', { issues });
    return deps.exit(1);
  }
}

export const env: Env = loadEnv(process.env);
