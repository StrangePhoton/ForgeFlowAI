import { FormEvent, useState } from "react";
import { ApiError, runAnalytics } from "../api";
import type { AnalyticsIntent, AnalyticsResult } from "../types";

const INTENTS: { id: AnalyticsIntent; title: string; detail: string }[] = [
  {
    id: "fleet_activity",
    title: "Fleet activity",
    detail: "Rank vehicles by recorded alarm, event, and work-order counts.",
  },
  {
    id: "site_activity",
    title: "Site activity",
    detail: "Compare recorded vehicle, event, alarm, and work-order counts by site.",
  },
  {
    id: "maintenance_alarms",
    title: "Maintenance alarms",
    detail: "Report recorded alarm severity, alarm-code frequency, and counts by vehicle.",
  },
];

export function AnalyticsPage() {
  const [intent, setIntent] = useState<AnalyticsIntent>("fleet_activity");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<AnalyticsResult | null>(null);

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      setResult(await runAnalytics(intent, note));
    } catch (err) {
      setResult(null);
      if (err instanceof ApiError && err.status === 403) {
        setError("Your role cannot run operational analytics.");
      } else {
        setError(err instanceof ApiError ? err.message : "Analytics failed");
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="panel">
      <h1>Operational analytics</h1>
      <p className="muted">
        Read-only counts from a pinned LakeForge snapshot. This is not a live query, and it cannot
        create work orders or join vehicle ids to ForgeFlow equipment.
      </p>
      <form className="stack" onSubmit={onSubmit}>
        <fieldset className="intent-grid">
          <legend>Analytics capability</legend>
          {INTENTS.map((item) => (
            <label key={item.id} className={intent === item.id ? "intent selected" : "intent"}>
              <input
                type="radio"
                name="intent"
                value={item.id}
                checked={intent === item.id}
                onChange={() => setIntent(item.id)}
              />
              <span>
                <strong>{item.title}</strong>
                <small className="muted">{item.detail}</small>
              </span>
            </label>
          ))}
        </fieldset>
        <label>
          <span>Optional note (untrusted, ignored for tool selection)</span>
          <textarea value={note} onChange={(event) => setNote(event.target.value)} />
        </label>
        {error ? <p className="error">{error}</p> : null}
        <button type="submit" disabled={busy}>
          {busy ? "Running…" : "Run analytics"}
        </button>
      </form>
      {busy ? <p className="muted">Loading snapshot…</p> : null}
      {!busy && !result && !error ? (
        <p className="muted">Choose a capability and run it against the pinned snapshot.</p>
      ) : null}
      {result ? <AnalyticsReport result={result} /> : null}
    </section>
  );
}

function AnalyticsReport({ result }: { result: AnalyticsResult }) {
  return (
    <>
      <section className="panel">
        <h2>Findings</h2>
        <p>
          <span className={`badge ${result.status}`}>{result.status}</span>
        </p>
        <p>{result.summary}</p>
        {result.findings.length === 0 ? (
          <p className="muted">No factual findings were produced.</p>
        ) : (
          <ul>
            {result.findings.map((item) => (
              <li key={`${item.entity_id ?? "row"}-${item.statement}`}>
                {item.statement}
                {item.entity_id ? <span className="muted"> · {item.entity_id}</span> : null}
              </li>
            ))}
          </ul>
        )}
      </section>
      {result.rankings.length > 0 ? (
        <section className="panel">
          <h2>Rankings</h2>
          <table>
            <thead>
              <tr>
                <th>Entity</th>
                <th>Alarms</th>
                <th>Events</th>
                <th>Work orders</th>
                <th>Vehicles</th>
              </tr>
            </thead>
            <tbody>
              {result.rankings.map((row) => (
                <tr key={row.entity_id}>
                  <td>
                    {row.entity_id}
                    {row.label !== row.entity_id ? ` · ${row.label}` : ""}
                  </td>
                  <td>{row.alarm_count ?? "—"}</td>
                  <td>{row.event_count ?? "—"}</td>
                  <td>{row.work_order_count ?? "—"}</td>
                  <td>{row.vehicle_count ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      ) : null}
      {result.distributions.length > 0 ? (
        <section className="panel">
          <h2>Distributions</h2>
          <table>
            <thead>
              <tr>
                <th>Name</th>
                <th>Count</th>
              </tr>
            </thead>
            <tbody>
              {result.distributions.map((item) => (
                <tr key={item.name}>
                  <td>{item.name}</td>
                  <td>{item.count}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      ) : null}
      <section className="panel">
        <h2>Provenance</h2>
        <dl className="provenance">
          <dt>Product</dt>
          <dd>{result.product ?? "—"}</dd>
          <dt>Run id</dt>
          <dd>{result.provenance.run_id ?? "—"}</dd>
          <dt>Descriptor version</dt>
          <dd>{result.provenance.descriptor_version ?? "unverified"}</dd>
          <dt>Published version</dt>
          <dd>{result.provenance.published_version ?? "unverified"}</dd>
          <dt>Publication status</dt>
          <dd>{result.provenance.publication_status ?? "unverified"}</dd>
          <dt>Classification</dt>
          <dd>{result.provenance.classification ?? "—"}</dd>
          <dt>Freshness</dt>
          <dd>{result.provenance.freshness ?? "—"}</dd>
          <dt>Snapshot SHA-256</dt>
          <dd className="mono">{result.provenance.snapshot_sha256 ?? "—"}</dd>
          <dt>Contract commit</dt>
          <dd className="mono">{result.provenance.contract_commit ?? "—"}</dd>
        </dl>
      </section>
      <section className="panel">
        <h2>Limitations</h2>
        <ul>
          {result.limitations.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      </section>
    </>
  );
}
