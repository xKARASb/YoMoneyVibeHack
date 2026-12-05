import { defineConfig } from 'vite';
import { env } from 'node:process';

const service = (prefix: string, target: string) => ({
  target,
  changeOrigin: true,
  rewrite: (path: string) => path.slice(prefix.length) || '/',
});
export default defineConfig({
  server: { proxy: {
    '/service': service('/service', env.RANSHE_URL || 'http://127.0.0.1:8000'),
    '/journal-api': service('/journal-api', env.JOURNAL_URL || 'http://127.0.0.1:8001'),
  } },
});
