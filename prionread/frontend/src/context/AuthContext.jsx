import { createContext, useState, useEffect } from 'react';
import { authService } from '../services/auth.service';

export const AuthContext = createContext();

export const AuthProvider = ({ children }) => {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    // Ask the server who is logged in. When PrionRead is served natively by
    // PrionLab the PrionLab session answers (no separate login); with the
    // old Node backend the stored token does. A plain fetch, not the axios
    // instance: its 401 handler would bounce the login page to itself.
    const storedUser = authService.getCurrentUser();
    const token = localStorage.getItem('token');
    const base = import.meta.env.VITE_API_URL || '/prionread/api';
    fetch(`${base}/auth/me`, {
      credentials: 'same-origin',
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data?.user) {
          setUser(data.user);
          localStorage.setItem('user', JSON.stringify(data.user));
          if (data.native) {
            localStorage.setItem('pr_native', '1');
            if (!token) localStorage.setItem('token', 'session');
          } else {
            localStorage.removeItem('pr_native');
          }
        } else if (storedUser && !localStorage.getItem('pr_native')) {
          setUser(storedUser);
        }
      })
      .catch(() => { if (storedUser) setUser(storedUser); })
      .finally(() => setLoading(false));
  }, []);

  const login = async (email, password) => {
    const data = await authService.login(email, password);
    setUser(data.user);
    return data;
  };

  const logout = () => {
    const native = localStorage.getItem('pr_native');
    authService.logout();
    localStorage.removeItem('pr_native');
    setUser(null);
    // Native: the session is PrionLab's, so log out there.
    if (native) window.location.href = '/logout';
  };

  const updateUser = (patch) => {
    setUser((prev) => {
      if (!prev) return prev;
      const updated = { ...prev, ...patch };
      localStorage.setItem('user', JSON.stringify(updated));
      return updated;
    });
  };

  const isAdmin = user?.role === 'admin';
  const isStudent = user?.role === 'student';

  return (
    <AuthContext.Provider value={{ user, loading, login, logout, updateUser, isAdmin, isStudent }}>
      {children}
    </AuthContext.Provider>
  );
};
