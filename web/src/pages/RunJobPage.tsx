import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, formatTime, type Job, jobTitle, stateLabel } from "../api";

const EXAMPLE = `import time

for step in range(1, 6):
    print(f"Working on step {step} of 5")
    time.sleep(1)

# Files saved in the working directory come back as output.
with open("result.txt", "w") as f:
    f.write("The answer is 42\\n")

print("Done")
`;

const IMAGES = ["python:3.12-alpine", "python:3.12-slim", "alpine:3.20", "ubuntu:24.04"];

export function RunJobPage() {
  const [kind, setKind] = useState<"python" | "image">("python");
  const [script, setScript] = useState(EXAMPLE);
  const [image, setImage] = useState(IMAGES[2]);
  const [command, setCommand] = useState('echo "hello from a container"');
  const [limit, setLimit] = useState(60);
  const navigate = useNavigate();
  const client = useQueryClient();
  const jobs = useQuery({
    queryKey: ["jobs"],
    queryFn: () => api<{ jobs: Job[] }>("/jobs"),
    refetchInterval: 2000,
  });
  const submit = useMutation({
    mutationFn: () =>
      api<Job>("/jobs", {
        method: "POST",
        body:
          kind === "python"
            ? { kind, script, max_runtime_s: limit }
            : { kind, image, command: ["sh", "-c", command], max_runtime_s: limit },
      }),
    onSuccess: (job) => {
      client.invalidateQueries({ queryKey: ["me"] });
      navigate(`/jobs/${job.id}`);
    },
  });

  function onSubmit(event: FormEvent) {
    event.preventDefault();
    submit.mutate();
  }

  return (
    <>
      <h1>Run a job</h1>
      <form className="job-form" onSubmit={onSubmit}>
        <fieldset className="choice">
          <legend>What do you want to run?</legend>
          <label>
            <input type="radio" name="kind" checked={kind === "python"} onChange={() => setKind("python")} />
            Python script
          </label>
          <label>
            <input type="radio" name="kind" checked={kind === "image"} onChange={() => setKind("image")} />
            Docker image and command
          </label>
        </fieldset>

        {kind === "python" ? (
          <label>
            Script
            <textarea className="code" rows={13} spellCheck={false} value={script} onChange={(e) => setScript(e.target.value)} />
          </label>
        ) : (
          <>
            <label>
              Image
              <select value={image} onChange={(e) => setImage(e.target.value)}>
                {IMAGES.map((name) => (
                  <option key={name}>{name}</option>
                ))}
              </select>
            </label>
            <label>
              Command
              <input className="code" spellCheck={false} value={command} onChange={(e) => setCommand(e.target.value)} />
            </label>
          </>
        )}

        <label className="limit">
          Stop after
          <span>
            <input
              type="number"
              min={1}
              max={3600}
              required
              value={limit}
              onChange={(e) => setLimit(Number(e.target.value))}
            />{" "}
            seconds
          </span>
        </label>
        <p className="hint">
          Holds {limit.toLocaleString()} credits while it runs. You pay 1 credit a second for the time it uses, and the
          rest comes back. Jobs get 1 CPU and 1 GB of memory, with no internet access.
        </p>
        <p className="hint">The machine's owner can see your code and data, so don't include secrets.</p>
        {submit.isError && (
          <p className="error" role="alert">
            {submit.error.message}
          </p>
        )}
        <button className="primary" disabled={submit.isPending}>
          Run job
        </button>
      </form>

      <section>
        <h2>Your jobs</h2>
        {jobs.data && jobs.data.jobs.length === 0 && <p className="hint">Jobs you run will appear here.</p>}
        <ul className="rows">
          {jobs.data?.jobs.map((job) => (
            <li key={job.id}>
              <Link to={`/jobs/${job.id}`} className="row-link">
                <code>{jobTitle(job)}</code>
                <span className={`state state-${job.state}`}>{stateLabel(job.state)}</span>
                <span className="row-meta">{job.cost === null ? "In progress" : `${job.cost} credits`}</span>
                <span className="row-meta">{formatTime(job.created_at)}</span>
              </Link>
            </li>
          ))}
        </ul>
      </section>
    </>
  );
}
