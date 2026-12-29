import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";

export function AuthPage({ mode }: { mode: "signup" | "login" }) {
  const signingUp = mode === "signup";
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const client = useQueryClient();
  const submit = useMutation({
    mutationFn: () => api(`/auth/${mode}`, { method: "POST", body: { email, password } }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["me"] }),
  });

  function onSubmit(event: FormEvent) {
    event.preventDefault();
    submit.mutate();
  }

  return (
    <main className="auth">
      <section className="auth-pitch">
        <p className="brand">O-Market</p>
        <h1>Pay by the second for someone else's idle computer.</h1>
        <p>Run your code on a stranger's machine, or earn credits by sharing yours.</p>
      </section>
      <form className="auth-form" onSubmit={onSubmit}>
        <h2>{signingUp ? "Create your account" : "Log in"}</h2>
        {signingUp && <p className="hint">You start with 10,000 credits, enough for about 2¾ hours of running time.</p>}
        <label>
          Email
          <input type="email" autoComplete="email" required value={email} onChange={(e) => setEmail(e.target.value)} />
        </label>
        <label>
          Password
          <input
            type="password"
            autoComplete={signingUp ? "new-password" : "current-password"}
            required
            minLength={signingUp ? 8 : undefined}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>
        {submit.isError && (
          <p className="error" role="alert">
            {submit.error.message}
          </p>
        )}
        <button className="primary" disabled={submit.isPending}>
          {signingUp ? "Create account" : "Log in"}
        </button>
        <p className="hint">
          {signingUp ? "Already have an account? " : "New here? "}
          <Link to={signingUp ? "/login" : "/signup"}>{signingUp ? "Log in" : "Create an account"}</Link>
        </p>
      </form>
    </main>
  );
}
