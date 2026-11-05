import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, NavLink, Navigate, Route, Routes } from "react-router-dom";
import { api, type Me } from "./api";
import { AuthPage } from "./pages/AuthPage";
import { CreditsPage } from "./pages/CreditsPage";
import { HostingPage } from "./pages/HostingPage";
import { JobPage } from "./pages/JobPage";
import { RunJobPage } from "./pages/RunJobPage";

export function useMe() {
  return useQuery({ queryKey: ["me"], queryFn: () => api<Me>("/me"), refetchInterval: 2000 });
}

export function App() {
  const me = useMe();
  if (me.isPending) return null;
  if (me.isError) {
    return (
      <Routes>
        <Route path="/signup" element={<AuthPage mode="signup" />} />
        <Route path="/login" element={<AuthPage mode="login" />} />
        <Route path="*" element={<Navigate to="/signup" replace />} />
      </Routes>
    );
  }
  return (
    <>
      <Header me={me.data} />
      <main className="page">
        <Routes>
          <Route path="/" element={<RunJobPage />} />
          <Route path="/jobs/:id" element={<JobPage />} />
          <Route path="/hosting" element={<HostingPage />} />
          <Route path="/credits" element={<CreditsPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </main>
    </>
  );
}

function Header({ me }: { me: Me }) {
  const client = useQueryClient();
  const logOut = useMutation({
    mutationFn: () => api("/auth/logout", { method: "POST", body: {} }),
    onSuccess: () => client.clear(),
    onSettled: () => window.location.assign("/login"),
  });
  return (
    <header className="header">
      <Link to="/" className="brand">
        O-Market
      </Link>
      <nav aria-label="Main">
        <NavLink to="/" end>
          Run a job
        </NavLink>
        <NavLink to="/hosting">Share a machine</NavLink>
      </nav>
      <div className="account">
        <Link to="/credits" className="balance" aria-label={`${me.balance} credits. View history`}>
          <span data-testid="balance">{me.balance.toLocaleString()}</span> credits
        </Link>
        <button className="quiet" onClick={() => logOut.mutate()}>
          Log out
        </button>
      </div>
    </header>
  );
}
