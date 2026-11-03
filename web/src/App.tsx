import { useEffect, useState } from "react";

type Status = "checking" | "ok" | "unavailable";

// Placeholder until milestone 5: proves the browser reaches the backend through the proxy.
export function App() {
  const [status, setStatus] = useState<Status>("checking");

  useEffect(() => {
    fetch("/api/readyz")
      .then((response) => setStatus(response.ok ? "ok" : "unavailable"))
      .catch(() => setStatus("unavailable"));
  }, []);

  return (
    <main style={{ fontFamily: "system-ui, sans-serif", margin: "4rem auto", maxWidth: "32rem", padding: "0 1rem" }}>
      <h1>O-Market</h1>
      <p>Rent out your idle computer, or rent compute to run your jobs.</p>
      <p>Backend: {status}</p>
    </main>
  );
}
