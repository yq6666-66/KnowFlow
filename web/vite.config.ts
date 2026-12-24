import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const proxy = {
  '/api': { target: process.env.KNOWFLOW_API ?? 'http://127.0.0.1:8765', changeOrigin: false },
}
export default defineConfig({
  plugins: [react()],
  server: { host: '127.0.0.1', port: 5177, proxy },
  preview: { proxy },
})
