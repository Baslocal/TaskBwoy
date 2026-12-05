/// <reference types="vitest/config" />
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Pure static SPA. `vite build` emits to ui/dist with base '/'. The production
// host runs no Node; the dev `server.proxy` only affects `vite dev` and is never
// part of a build. The Coordinator serves index.html as the SPA fallback for
// unknown non-/v1 GET paths (BrowserRouter / history mode).
export default defineConfig({
  base: '/',
  plugins: [react()],
  build: {
    outDir: 'dist',
    sourcemap: false,
  },
  server: {
    proxy: {
      '/v1': {
        target: 'http://127.0.0.1:41245',
        changeOrigin: true,
        ws: true,
      },
    },
  },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: './src/test/setup.ts',
    css: false,
    include: ['src/**/*.{test,spec}.{ts,tsx}'],
    exclude: ['node_modules', 'dist', 'e2e'],
  },
})
