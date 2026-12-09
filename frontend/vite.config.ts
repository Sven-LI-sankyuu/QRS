import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
// @ts-expect-error 原生 Node 构建检查同时供独立命令使用。
import { checkBuildInputs } from './server/check-build-inputs.mjs'

checkBuildInputs()

const backendHost = process.env.QRS_BACKEND_HOST ?? '127.0.0.1'
const backendPort = process.env.QRS_BACKEND_PORT ?? '18999'
const backendUrl = `http://${backendHost}:${backendPort}`
const frontendPort = Number(process.env.QRS_FRONTEND_PORT ?? '16888')
const proxy = { '/api': backendUrl, '/health': backendUrl }
const sourceRoot = `${import.meta.dirname}/src`
const manualRoot = `${import.meta.dirname}/../docs/manual`
const buildDirectory = process.env.QRS_FRONTEND_BUILD_DIR

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: [
      { find: '@/router', replacement: `${sourceRoot}/router.tsx` },
      { find: '@', replacement: sourceRoot },
      { find: '@manual', replacement: manualRoot },
    ],
  },
  server: {
    port: frontendPort,
    strictPort: true,
    proxy,
    fs: { allow: [import.meta.dirname, manualRoot] },
  },
  preview: { port: frontendPort, strictPort: true, proxy },
  build: buildDirectory ? { outDir: buildDirectory } : undefined,
})
