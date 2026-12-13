import { eq, and } from 'drizzle-orm';
import { db } from '../../db/client.js';
import { users } from '../../db/schema.js';

export type User = typeof users.$inferSelect;
export type NewUser = typeof users.$inferInsert;

export async function findByProviderSub(providerSub: string, provider: 'firebase' = 'firebase') {
  const result = await db.select().from(users).where(and(eq(users.providerSub, providerSub), eq(users.provider, provider)));
  return result[0] || null;
}

export async function findById(id: string) {
  const result = await db.select().from(users).where(eq(users.id, id));
  return result[0] || null;
}

export async function create(user: NewUser) {
  const result = await db.insert(users).values(user).returning();
  return result[0];
}

/**
 * Crea o recupera el usuario y refresca email, nombre y avatar con lo que trae el ID token de
 * Firebase. Corre en cada petición autenticada del host (también en el forward_auth del gateway).
 *
 * Primero lee: si el usuario ya existe con el mismo perfil, lo devuelve sin escribir. Una lectura
 * no abre transacción de escritura, así que su COMMIT no espera a la réplica síncrona de R1
 * (ADR 0035) ni bloquea la fila: con escritura, las peticiones de un mismo usuario se encolaban
 * sobre su fila y cada una esperaba el flush del WAL en la réplica.
 *
 * Si no existe o cambió, escribe con un solo `INSERT ... ON CONFLICT (provider, provider_sub)
 * DO UPDATE`: dos primeros logins concurrentes siguen sin poder duplicarlo.
 */
export async function upsertByProvider(userData: { providerSub: string; email?: string | null; displayName?: string | null; avatarUrl?: string | null; provider?: 'firebase' }) {
  const provider = userData.provider || 'firebase';
  const profile = {
    email: userData.email ?? null,
    displayName: userData.displayName ?? null,
    avatarUrl: userData.avatarUrl ?? null,
  };
  const existing = await findByProviderSub(userData.providerSub, provider);
  if (
    existing &&
    existing.email === profile.email &&
    existing.displayName === profile.displayName &&
    existing.avatarUrl === profile.avatarUrl
  ) {
    return existing;
  }
  const result = await db
    .insert(users)
    .values({ provider, providerSub: userData.providerSub, ...profile })
    .onConflictDoUpdate({
      target: [users.provider, users.providerSub],
      set: { ...profile, updatedAt: new Date() },
    })
    .returning();
  return result[0];
}
