import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

export default defineConfig({
  plugins: [react()],
  build: { outDir: 'dist' },
  server: {
    host: 'localhost',
    // Keep Host and Origin paired for the server's localhost and WebAuthn checks.
    proxy: { '/api': { target: 'http://127.0.0.1:42917', changeOrigin: false } },
  },
})
