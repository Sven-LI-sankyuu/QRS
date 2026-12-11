/** 官网独立打包，共用应用源码与人类手册，支持项目子路径和自定义域名根路径。 */
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
// @ts-expect-error 原生 Node 构建检查同时供独立命令使用。
import { checkBuildInputs } from './server/check-build-inputs.mjs'
import { pagesBase } from './scripts/pages-base.mjs'

checkBuildInputs()

export default defineConfig({
  base: pagesBase(process.env.QRS_PAGES_BASE),
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      '@': `${import.meta.dirname}/src`,
      '@manual': `${import.meta.dirname}/../docs/manual`,
    },
  },
  build: {
    outDir: 'dist-pages',
    rollupOptions: { input: `${import.meta.dirname}/pages.html` },
  },
})
