import axios from 'axios';

const API_URL = import.meta.env.VITE_API_URL || '/prionread/api';

const api = axios.create({
  baseURL: API_URL,
  headers: { 'Content-Type': 'application/json' },
});

api.interceptors.request.use(
  (config) => {
    const token = localStorage.getItem('token');
    if (token) config.headers.Authorization = `Bearer ${token}`;
    return config;
  },
  (error) => Promise.reject(error)
);

api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      const native = localStorage.getItem('pr_native');
      localStorage.removeItem('token');
      localStorage.removeItem('user');
      // Native: the PrionLab session ended — its login page brings us back.
      window.location.href = native ? '/login?next=/prionread/' : '/prionread/login';
    }
    return Promise.reject(error);
  }
);

export default api;
