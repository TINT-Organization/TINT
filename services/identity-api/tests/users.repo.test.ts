import { describe, it, expect, vi, beforeEach } from 'vitest';

const { whereMock, returningMock, valuesMock, onConflictMock } = vi.hoisted(() => ({
  whereMock: vi.fn(),
  returningMock: vi.fn(),
  valuesMock: vi.fn(),
  onConflictMock: vi.fn(),
}));

vi.mock('../src/db/client.js', () => ({
  db: {
    select: () => ({ from: () => ({ where: whereMock }) }),
    insert: () => ({
      values: (v: unknown) => (
        valuesMock(v),
        {
          returning: returningMock,
          onConflictDoUpdate: (cfg: unknown) => (onConflictMock(cfg), { returning: returningMock }),
        }
      ),
    }),
    update: () => ({ set: () => ({ where: () => ({ returning: returningMock }) }) }),
  },
  pool: { end: () => Promise.resolve() },
}));

import { users } from '../src/db/schema.js';
import {
  findByProviderSub,
  findById,
  create,
  upsertByProvider,
} from '../src/modules/users/users.repo.js';

const row = {
  id: 'u1',
  provider: 'firebase',
  providerSub: 'sub-1',
  email: 'a@b.c',
  displayName: 'AB',
  avatarUrl: null,
};

beforeEach(() => {
  vi.clearAllMocks();
});

describe('users.repo', () => {
  it('findByProviderSub retorna la fila o null', async () => {
    whereMock.mockResolvedValueOnce([row]);
    await expect(findByProviderSub('sub-1')).resolves.toEqual(row);
    whereMock.mockResolvedValueOnce([]);
    await expect(findByProviderSub('nope')).resolves.toBeNull();
  });

  it('findById retorna la fila o null', async () => {
    whereMock.mockResolvedValueOnce([row]);
    await expect(findById('u1')).resolves.toEqual(row);
    whereMock.mockResolvedValueOnce([]);
    await expect(findById('missing')).resolves.toBeNull();
  });

  it('create inserta y retorna', async () => {
    returningMock.mockResolvedValueOnce([row]);
    await expect(
      create({ provider: 'firebase', providerSub: 'sub-1' }),
    ).resolves.toEqual(row);
  });

  it('upsertByProvider no escribe si el usuario ya existe con el mismo perfil', async () => {
    // Cada petición autenticada pasa por aquí: sin cambios no hay escritura, así que el COMMIT no
    // espera a la réplica síncrona (R1, ADR 0035) ni bloquea la fila del usuario.
    whereMock.mockResolvedValueOnce([row]);
    const result = await upsertByProvider({ providerSub: 'sub-1', email: 'a@b.c', displayName: 'AB' });
    expect(result).toEqual(row);
    expect(valuesMock).not.toHaveBeenCalled();
    expect(onConflictMock).not.toHaveBeenCalled();
  });

  it('upsertByProvider crea con un solo INSERT ... ON CONFLICT (provider, provider_sub) si no existe', async () => {
    whereMock.mockResolvedValueOnce([]);
    returningMock.mockResolvedValueOnce([row]);
    const result = await upsertByProvider({ providerSub: 'sub-1', email: 'a@b.c', displayName: 'AB' });
    expect(result).toEqual(row);
    // La escritura sigue siendo el upsert atómico: dos primeros logins concurrentes no duplican al usuario.
    expect(valuesMock).toHaveBeenCalledWith({
      provider: 'firebase',
      providerSub: 'sub-1',
      email: 'a@b.c',
      displayName: 'AB',
      avatarUrl: null,
    });
    const cfg = onConflictMock.mock.calls[0][0];
    expect(cfg.target).toEqual([users.provider, users.providerSub]);
  });

  it('upsertByProvider refresca email, nombre y avatar si el usuario ya existía con otro perfil', async () => {
    whereMock.mockResolvedValueOnce([row]);
    returningMock.mockResolvedValueOnce([{ ...row, displayName: 'Nuevo' }]);
    await upsertByProvider({ providerSub: 'sub-1', email: 'n@b.c', displayName: 'Nuevo', avatarUrl: 'http://img' });
    const { set } = onConflictMock.mock.calls[0][0];
    expect(set).toMatchObject({ email: 'n@b.c', displayName: 'Nuevo', avatarUrl: 'http://img' });
    expect(set.updatedAt).toBeInstanceOf(Date);
  });

  it('upsertByProvider trata un campo ausente del token como null al comparar', async () => {
    whereMock.mockResolvedValueOnce([{ ...row, avatarUrl: 'http://img' }]);
    returningMock.mockResolvedValueOnce([row]);
    await upsertByProvider({ providerSub: 'sub-1', email: 'a@b.c', displayName: 'AB' });
    // El token ya no trae avatar: se escribe null, como hacía el upsert de siempre.
    expect(onConflictMock.mock.calls[0][0].set).toMatchObject({ avatarUrl: null });
  });
});
