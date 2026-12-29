import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, formatTime, type LedgerEntry } from "../api";
import { useMe } from "../App";

function entryLabel(entry: LedgerEntry): string {
  if (entry.kind === "signup_grant") return "Signup credits";
  if (entry.kind === "job_hold") return "Held for a job";
  if (entry.kind === "job_settle") return entry.own_job ? "Returned from a job" : "Earned from a job";
  return entry.kind;
}

export function CreditsPage() {
  const me = useMe();
  const ledger = useQuery({
    queryKey: ["ledger"],
    queryFn: () => api<{ entries: LedgerEntry[] }>("/ledger"),
    refetchInterval: 2000,
  });
  return (
    <>
      <h1>{me.data?.balance.toLocaleString()} credits</h1>
      <p className="lede">Every credit that has moved in or out of your account.</p>
      <ul className="rows">
        {ledger.data?.entries.map((entry, index) => (
          <li key={index} className="row">
            <span>{entry.job_id ? <Link to={`/jobs/${entry.job_id}`}>{entryLabel(entry)}</Link> : entryLabel(entry)}</span>
            <span className="row-meta">{formatTime(entry.created_at)}</span>
            <strong className={entry.amount > 0 ? "amount-in" : "amount-out"} data-testid="ledger-amount">
              {entry.amount > 0 ? "+" : "−"}
              {Math.abs(entry.amount).toLocaleString()}
            </strong>
          </li>
        ))}
      </ul>
    </>
  );
}
