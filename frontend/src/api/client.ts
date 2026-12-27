import axios from 'axios'

const client = axios.create({
  baseURL: '/api',
  headers: { 'Content-Type': 'application/json' },
  timeout: 15_000,
})

// 自动注入 JWT token
client.interceptors.request.use((config) => {
  try {
    const raw = localStorage.getItem('tradeflux:token')
    if (raw) {
      const { state } = JSON.parse(raw)
      if (state?.token) {
        config.headers.Authorization = `Bearer ${state.token}`
      }
    }
  } catch {}
  return config
})

client.interceptors.response.use(
  (r) => r,
  (err) => {
    const msg = err.response?.data?.detail ?? err.message ?? 'Request failed'
    console.error('[API]', msg)
    return Promise.reject(Object.assign(new Error(msg), { status: err.response?.status }))
  }
)

export default client
