import react from '@vitejs/plugin-react';
import { configDefaults, defineConfig } from 'vitest/config';

export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./vitest.setup.mjs'],
    // Playwright owns e2e/; Vitest would otherwise collect its specs.
    exclude: [...configDefaults.exclude, 'e2e/**'],
  },
});
