export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

export async function api<T>(path: string, options: { method?: string; body?: unknown } = {}): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method: options.method ?? "GET",
    headers: options.body === undefined ? undefined : { "Content-Type": "application/json" },
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const detail = typeof body?.detail === "string" ? body.detail : "Something went wrong. Try again.";
    throw new ApiError(response.status, detail);
  }
  return response.json();
}

export type Me = { id: string; email: string; balance: number };

export type Job = {
  id: string;
  kind: "python" | "image";
  image: string;
  command: string[];
  max_runtime_s: number;
  hold: number;
  state: string;
  reason: string;
  exit_code: number | null;
  attempt: number;
  cancel_requested: boolean;
  started_at: string | null;
  ended_at: string | null;
  cost: number | null;
  settled_at: string | null;
  created_at: string;
  host_name: string | null;
  output_bytes: number;
  logs_truncated: boolean;
};

export type Host = {
  id: string;
  name: string;
  online: boolean;
  running: number;
  slots: number | null;
  jobs_paid: number;
  earned: number;
};

export type HostJob = {
  id: string;
  state: string;
  cost: number | null;
  ended_at: string | null;
  host_name: string;
};

export type LedgerEntry = {
  created_at: string;
  kind: string;
  amount: number;
  own_job: boolean;
  job_id: string | null;
};

const STATE_LABELS: Record<string, string> = {
  pending_submit: "Waiting for a machine",
  queued: "Waiting for a machine",
  assigned: "Waiting for a machine",
  unschedulable: "No machine is online",
  starting: "Starting",
  running: "Running",
  succeeded: "Finished",
  failed: "Failed",
  cancelled: "Cancelled",
  lost: "Lost",
};

export const stateLabel = (state: string) => STATE_LABELS[state] ?? state;

export function jobTitle(job: Job): string {
  if (job.kind === "image") return `${job.image}: ${job.command.join(" ")}`;
  const firstLine = job.command[3]?.split("\n").find((line) => line.trim()) ?? "";
  return firstLine.length > 60 ? `${firstLine.slice(0, 60)}…` : firstLine;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} bytes`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export const formatTime = (iso: string) =>
  new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
