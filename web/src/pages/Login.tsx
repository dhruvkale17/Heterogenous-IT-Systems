import { useState } from "react";
import type { FormEvent } from "react";
import { Navigate } from "react-router-dom";
import { useAuth } from "../AuthContext";
import { testids } from "../testids";

const API_BASE_URL = import.meta.env.VITE_API_URL || "http://localhost:8010";

export default function Login() {
  const { user, login } = useAuth();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (user) return <Navigate to="/dashboard" replace />;

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      await login(email, password);
    } catch (err: any) {
      setError(err.message || "Login failed");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="auth-page">
      <form className="auth-card" onSubmit={onSubmit}>
        <h1>Leave Management System</h1>
        <p className="auth-subtitle">Sign in to continue</p>

        <label htmlFor="email">Email</label>
        <input
          id="email"
          data-testid={testids.loginEmail}
          type="email"
          autoComplete="username"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          required
        />

        <label htmlFor="password">Password</label>
        <input
          id="password"
          data-testid={testids.loginPassword}
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          required
        />

        {error && (
          <div className="error-banner" data-testid={testids.loginError}>
            {error}
          </div>
        )}

        <button data-testid={testids.loginSubmit} type="submit" disabled={submitting}>
          {submitting ? "Signing in…" : "Sign in"}
        </button>

        <div className="auth-divider">or</div>

        <a className="sso-link" href={`${API_BASE_URL}/api/auth/oidc/login`}>
          Sign in with Nextcloud
        </a>

        <div className="demo-hint">
          Demo accounts: alice@corp.com · bob@corp.com · maya@corp.com (manager) — password
          demo1234
        </div>
      </form>
    </div>
  );
}
