import { S3Client, HeadObjectCommand, DeleteObjectCommand } from '@aws-sdk/client-s3';
import { env } from '../../config/env.js';
import { getBreaker } from '../../resilience/breakers.js';
import type { CircuitBreaker } from '../../resilience/circuitBreaker.js';

/** Consultas al bucket desde el servidor (endpoint interno, no el público). */
export interface MediaStore {
  /** HEAD del objeto: su tamaño real en bytes, o null si no existe. */
  stat(key: string): Promise<{ size: number } | null>;
  /** Borra el objeto (DeleteObject es idempotente en S3/MinIO). */
  remove(key: string): Promise<void>;
}

export interface S3StoreConfig {
  endpoint: string;
  accessKey: string;
  secretKey: string;
  bucket: string;
  region: string;
  /** Cliente inyectable para pruebas. */
  client?: Pick<S3Client, 'send'>;
}

export function createS3Store(config: S3StoreConfig): MediaStore {
  const client =
    config.client ??
    new S3Client({
      endpoint: config.endpoint,
      region: config.region,
      forcePathStyle: true,
      credentials: { accessKeyId: config.accessKey, secretAccessKey: config.secretKey },
    });
  return {
    async stat(key) {
      try {
        const head = await client.send(new HeadObjectCommand({ Bucket: config.bucket, Key: key }));
        return { size: head.ContentLength ?? 0 };
      } catch (err) {
        const e = err as { name?: string; $metadata?: { httpStatusCode?: number } };
        if (e.name === 'NotFound' || e.name === 'NoSuchKey' || e.$metadata?.httpStatusCode === 404) return null;
        throw err;
      }
    },
    async remove(key) {
      await client.send(new DeleteObjectCommand({ Bucket: config.bucket, Key: key }));
    },
  };
}

/**
 * Pasa cada consulta por el cortacircuitos `minio` (ADR 0038). Un objeto inexistente no es un fallo:
 * `stat` lo resuelve como null dentro de la llamada.
 */
export function guardMediaStore(inner: MediaStore, breaker: CircuitBreaker = getBreaker('minio')): MediaStore {
  return {
    stat: (key) => breaker.exec(() => inner.stat(key)),
    remove: (key) => breaker.exec(() => inner.remove(key)),
  };
}

let store: MediaStore | null = null;

export function getMediaStore(): MediaStore {
  if (!store) {
    store = guardMediaStore(createS3Store({
      endpoint: env.MINIO_ENDPOINT,
      accessKey: env.MINIO_ACCESS_KEY,
      secretKey: env.MINIO_SECRET_KEY,
      bucket: env.MINIO_BUCKET,
      region: env.MINIO_REGION,
    }));
  }
  return store;
}

/** Inyección para pruebas (null restaura el cliente por defecto). */
export function setMediaStore(next: MediaStore | null) {
  store = next;
}
