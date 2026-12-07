import { fileURLToPath, URL } from 'node:url';

import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    // `npm run dev` talks to `php artisan serve`; the browser stays same-origin.
    proxy: {
      '/api': 'http://127.0.0.1:8000',
    },
  },
});
