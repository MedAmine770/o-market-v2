import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { api, formatTime, type Host, type HostJob, stateLabel } from "../api";

type NewHost = { id: string; name: string; token: string; install_command: string };

export function HostingPage() {
  const client = useQueryClient();
  const [name, setName] = useState("");
  const [added, setAdded] = useState<NewHost | null>(null);
  const [copied, setCopied] = useState<"command" | "token" | null>(null);
  const hosts = useQuery({
    queryKey: ["hosts"],
    queryFn: () => api<{ hosts: Host[] }>("/hosts"),
    refetchInterval: 2000,
  });
  const jobs = useQuery({
    queryKey: ["host-jobs"],
    queryFn: () => api<{ jobs: HostJob[] }>("/host-jobs"),
    refetchInterval: 2000,
  });
  const add = useMutation({
    mutationFn: () => api<NewHost>("/hosts", { method: "POST", body: { name } }),
    onSuccess: (host) => {
      setAdded(host);
      setCopied(null);
      setName("");
      client.invalidateQueries({ queryKey: ["hosts"] });
    },
  });

  function onSubmit(event: FormEvent) {
    event.preventDefault();
    add.mutate();
  }

  async function copy(what: "command" | "token") {
    await navigator.clipboard.writeText(what === "token" ? added!.token : added!.install_command);
    setCopied(what);
  }

  const earned = hosts.data?.hosts.reduce((sum, host) => sum + host.earned, 0) ?? 0;

  return (
    <>
      <h1>Share a machine</h1>
      <p className="lede">Earn 1 credit for every second your machine runs someone's job.</p>

      <form className="inline-form" onSubmit={onSubmit}>
        <label>
          Machine name
          <input required maxLength={64} placeholder="Desktop at home" value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <button className="primary" disabled={add.isPending}>
          Add machine
        </button>
      </form>
      {add.isError && (
        <p className="error" role="alert">
          {add.error.message}
        </p>
      )}

      {added && (
        <section className="install">
          <h2>Install on {added.name}</h2>
          <p>Run this once in a terminal on that machine. It needs Docker.</p>
          <pre className="logs" data-testid="install-command" tabIndex={0}>
            {added.install_command}
          </pre>
          <button className="button" onClick={() => copy("command")}>
            {copied === "command" ? "Copied" : "Copy command"}
          </button>
          <p>It asks for this machine's token, and hides it as you paste. This is the only time the token is shown.</p>
          <pre className="logs" data-testid="host-token" tabIndex={0}>
            {added.token}
          </pre>
          <button className="button" onClick={() => copy("token")}>
            {copied === "token" ? "Copied" : "Copy token"}
          </button>
          <h3>What this gives access to</h3>
          <p className="hint">
            The agent controls Docker on your machine, which amounts to full control of it. Jobs run in containers with no
            internet, as an unprivileged user, with limits on CPU, memory and time. Containers aren't a perfect barrier, so
            only share a machine that doesn't hold anything you can't afford to lose. To stop sharing, run{" "}
            <code>docker rm -f omarket-host && docker volume rm omarket-host</code>.
          </p>
        </section>
      )}

      <section>
        <div className="section-head">
          <h2>Your machines</h2>
          {earned > 0 && <p className="earned">{earned.toLocaleString()} credits earned</p>}
        </div>
        {hosts.data?.hosts.length === 0 && <p className="hint">Add a machine above to start earning.</p>}
        <ul className="rows">
          {hosts.data?.hosts.map((host) => (
            <li key={host.id} className="row">
              <strong>{host.name}</strong>
              <span className={host.online ? "dot dot-on" : "dot"} data-testid="host-status">
                {host.online ? (host.running ? `Running ${host.running} of ${host.slots}` : "Online, waiting for jobs") : "Offline"}
              </span>
              <span className="row-meta">{host.jobs_paid} paid jobs</span>
              <span className="row-meta">{host.earned.toLocaleString()} credits</span>
            </li>
          ))}
        </ul>
      </section>

      <section>
        <h2>Jobs on your machines</h2>
        {jobs.data?.jobs.length === 0 && <p className="hint">Jobs your machines run will appear here.</p>}
        <ul className="rows">
          {jobs.data?.jobs.map((job) => (
            <li key={job.id} className="row">
              <strong>{job.host_name}</strong>
              <span className={`state state-${job.state}`}>{stateLabel(job.state)}</span>
              <span className="row-meta">{job.cost === null ? "In progress" : `${job.cost} credits`}</span>
              <span className="row-meta">{job.ended_at ? formatTime(job.ended_at) : ""}</span>
            </li>
          ))}
        </ul>
      </section>
    </>
  );
}
