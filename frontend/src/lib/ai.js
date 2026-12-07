import axios from 'axios'
import api from './axios'

// The AI service (ai-service/) is a separate process. In dev, vite proxies /ai to it;
// elsewhere set VITE_AI_URL. It accepts the same dashboard token as the Payments API.
const ai = axios.create({ baseURL: import.meta.env.VITE_AI_URL || '/ai' })

ai.interceptors.request.use((config) => {
  const token = localStorage.getItem('accessToken')
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

// An expired access token: let the main client refresh it (it owns the refresh cookie), retry once.
ai.interceptors.response.use(
  (res) => res,
  async (error) => {
    const original = error.config
    if (error.response?.status === 401 && !original._retry) {
      original._retry = true
      await api.get('/auth/me')
      original.headers.Authorization = `Bearer ${localStorage.getItem('accessToken')}`
      return ai(original)
    }
    return Promise.reject(error)
  }
)

export default ai
