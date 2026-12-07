import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    proxy: {
      // forward API + auth-cookie requests to the edge gateway (nginx), which
      // routes each path to Express or FastAPI. The frontend never knows which.
      '/v1': {
        target: 'http://localhost:8080',
        changeOrigin: true,
      },
      // the AI service (docker compose --profile ai), see ai-service/README.md
      '/ai': {
        target: 'http://localhost:8100',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/ai/, ''),
      },
    },
  },
})
