import { defineConfig } from 'vitest/config';

export default defineConfig({
  test: {
    globals: true,
    environment: 'node',
    // El schema de env exige FIREBASE_PROJECT_ID y un JWT_SECRET de 32 bytes o más: proveerlos en tests.
    env: { FIREBASE_PROJECT_ID: 'test-project', JWT_SECRET: 'test-jwt-secret-0123456789abcdef0123456789' },
    coverage: {
      provider: 'v8',
      reporter: ['text', 'lcov', 'json-summary'],
      include: ['src/**/*.ts'],
      exclude: ['src/server.ts', 'src/**/*.d.ts', 'src/db/client.ts', 'src/db/schema.ts'],
      thresholds: { lines: 85, functions: 85, branches: 85, statements: 85 },
    },
  },
});
