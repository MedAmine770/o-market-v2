import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, ApiError, formatBytes, type Job, stateLabel } from "../api";

const STEPS = ["Waiting", "Starting", "Running", "Done"];

function currentStep(state: string): number {
  if (state === "starting") return 1;
  if (state === "running") return 2;
  if (["succeeded", "failed", "cancelled", "lost"].includes(state)) return 3;
  return 0;
}

export function JobPage() {
  const { id } = useParams();
  const client = useQueryClient();
  const job = useQuery({
    queryKey: ["job", id],
    queryFn: () => api<Job>(`/jobs/${id}`),
    refetchInterval: (query) => (query.state.data?.settled_at ? false : 1000),
  });
  const settled = Boolean(job.data?.settled_at);
  const logs = useQuery({
    queryKey: ["logs", id],
    queryFn: async () => {
      const response = await fetch(`/api/jobs/${id}/logs`);
      if (!response.ok) throw new ApiError(response.status, "Could not load the logs.");
      return response.text();
    },
    refetchInterval: settled ? false : 1000,
  });
  const cancel = useMutation({
    mutationFn: () => api<Job>(`/jobs/${id}/cancel`, { method: "POST", body: {} }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["job", id] }),
  });

  // Once settled, get the final logs and the balance that includes the refund.
  useEffect(() => {
    if (!settled) return;
    client.invalidateQueries({ queryKey: ["logs", id] });
    client.invalidateQueries({ queryKey: ["me"] });
  }, [settled, client, id]);

  if (job.isError) {
    return (
      <>
        <h1>Job not found</h1>
        <p>
          It may belong to another account. <Link to="/">See your jobs</Link>
        </p>
      </>
    );
  }
  if (!job.data) return null;
  const j = job.data;
  const step = currentStep(j.state);

  return (
    <>
      <Link to="/" className="back">
        All jobs
      </Link>
      <div className="job-top">
        <div>
          <h1 data-testid="job-state">{stateLabel(j.state)}</h1>
          {j.reason && <p className="reason">{j.reason}</p>}
          {j.exit_code !== null && j.exit_code !== 0 && <p className="reason">Exit code {j.exit_code}</p>}
          <ol className="steps" aria-label="Progress">
            {STEPS.map((name, index) => (
              <li key={name} className={index < step || settled ? "done" : index === step ? "now" : ""}>
                {name}
              </li>
            ))}
          </ol>
          <p className="hint">
            {j.host_name ? `On ${j.host_name}` : "Not on a machine yet"}
            {j.attempt > 1 && `, attempt ${j.attempt}. An earlier machine dropped out, and you only pay for this one.`}
          </p>
          {!settled && (
            <button className="danger" disabled={j.cancel_requested || cancel.isPending} onClick={() => cancel.mutate()}>
              {j.cancel_requested ? "Cancelling" : "Cancel job"}
            </button>
          )}
        </div>
        <Meter job={j} />
      </div>

      <section>
        <div className="section-head">
          <h2>Output</h2>
          {j.output_bytes > 0 && (
            <a className="button" href={`/api/jobs/${j.id}/output`} download>
              Download files ({formatBytes(j.output_bytes)})
            </a>
          )}
        </div>
        <LogView text={logs.data ?? ""} settled={settled} truncated={j.logs_truncated} />
      </section>
    </>
  );
}

function Meter({ job }: { job: Job }) {
  const [now, setNow] = useState(() => Date.now());
  const running = job.state === "running" && job.started_at && !job.settled_at;
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(timer);
  }, [running]);

  let used = job.cost ?? 0;
  if (running) {
    const elapsed = Math.ceil((now - new Date(job.started_at!).getTime()) / 1000);
    used = Math.min(job.hold, Math.max(1, elapsed));
  }
  const digits = String(used).padStart(Math.max(4, String(job.hold).length), "0");

  return (
    <aside className={`meter ${running ? "meter-live" : ""}`} aria-label={`${used} credits used`}>
      <div className="meter-digits" data-testid="meter" aria-hidden="true">
        {[...digits].map((digit, index) => (
          <span key={index}>{digit}</span>
        ))}
      </div>
      <p className="meter-label">{job.settled_at ? "credits charged" : "credits used so far"}</p>
      <dl>
        <div>
          <dt>Held</dt>
          <dd>{job.hold.toLocaleString()}</dd>
        </div>
        <div>
          <dt>{job.settled_at ? "Returned" : "Could return"}</dt>
          <dd>{(job.hold - used).toLocaleString()}</dd>
        </div>
      </dl>
    </aside>
  );
}

function LogView({ text, settled, truncated }: { text: string; settled: boolean; truncated: boolean }) {
  const ref = useRef<HTMLPreElement>(null);
  useEffect(() => {
    if (ref.current) ref.current.scrollTop = ref.current.scrollHeight;
  }, [text]);
  return (
    <>
      <pre ref={ref} className="logs" data-testid="logs" tabIndex={0}>
        {text || (settled ? "This job printed nothing." : "Output appears here as the job prints it.")}
      </pre>
      {truncated && <p className="hint">The job printed more than 1 MB, so the rest was cut off.</p>}
    </>
  );
}
