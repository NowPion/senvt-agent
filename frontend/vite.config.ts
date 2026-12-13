import { defineConfig } from 'vitest/config';
import vue from '@vitejs/plugin-vue';
import tailwindcss from '@tailwindcss/vite';

const apiOrigin = process.env.VITE_API_ORIGIN || 'http://127.0.0.1:8000';

export default defineConfig({
  plugins: [vue(), tailwindcss()],
  server: {
    host: '0.0.0.0',
    port: 5173,
    proxy: {
      '/api': {
        target: apiOrigin,
        changeOrigin: true,
      },
      '/metrics': { target: apiOrigin, changeOrigin: true },
      '/healthz': {
        target: apiOrigin,
        changeOrigin: true,
      },
    },
  },
  build: {
    chunkSizeWarningLimit: 2500,
    rollupOptions: {
      output: {
        manualChunks: {
          'vendor-element': ['element-plus'],
          'vendor-monaco': ['monaco-editor/esm/vs/editor/editor.api'],
          'vendor-xterm': ['@xterm/xterm'],
        },
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
  },
});
