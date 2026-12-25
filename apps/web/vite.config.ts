import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

// https://vitejs.dev/config/
export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          // Keep Vite's __vitePreload helper in vendor-react so index.js never statically imports vendor-pdf
          if (id.includes('vite/preload-helper')) {
            return 'vendor-react';
          }
          if (!id.includes('node_modules')) return undefined;
          if (
            id.includes('jspdf') ||
            id.includes('html2canvas') ||
            id.includes('dompurify') ||
            id.includes('purify') ||
            id.includes('canvg')
          ) {
            return 'vendor-pdf';
          }
          if (id.includes('reactflow') || id.includes('@xyflow')) {
            return 'vendor-flow';
          }
          if (id.includes('firebase')) {
            return 'vendor-firebase';
          }
          if (id.includes('lucide-react')) {
            return 'vendor-icons';
          }
          if (
            id.includes('/react/') ||
            id.includes('/react-dom/') ||
            id.includes('/scheduler/') ||
            id.includes('@tanstack/react-query') ||
            id.includes('@tanstack/query-core')
          ) {
            return 'vendor-react';
          }
          return undefined;
        },
      },
    },
  },
  server: {
    port: 5173,
    watch: {
      usePolling: true,
      interval: 150,
      ignored: ['**/node_modules/**', '**/.git/**', '**/dist/**', '**/.venv/**', '**/tests/**'],
    },
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
})
