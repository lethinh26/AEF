import Link from "next/link";
import { readObserver } from "@/lib/observer-read";

type Quality = {
  source_id: string;
  repository: string;
  as_of: string;
  sync_status: string;
  freshness: {
    status: string;
    last_completed_at: string | null;
    age_seconds: number | null;
    stale_after_seconds: number;
    sync_interval_seconds: number;
    retry_after_at: string | null;
  };
  poll: {
    status: string;
    receipt: {
      schema_version: number;
      completed_at: string;
      collection_counts: Record<string, number>;
      fetched: number;
      inserted: number;
      duplicates: number;
      duplicate_fraction: number | null;
    } | null;
  };
  lag: {
    sample_limit: number;
    sample_size: number;
    sample_truncated: boolean;
    valid_lag_count: number;
    missing_event_time_count: number;
    invalid_time_count: number;
    p50_seconds: number | null;
    p95_seconds: number | null;
  };
};

function date(value: string | null) {
  return value ? new Date(value).toLocaleString("en", { timeZone: "UTC", timeZoneName: "short" }) : "Unavailable";
}

function duration(value: number | null) {
  if (value === null) return "Unavailable";
  if (value < 60) return `${value.toFixed(1)} s`;
  if (value < 3600) return `${(value / 60).toFixed(1)} min`;
  if (value < 86400) return `${(value / 3600).toFixed(1)} h`;
  return `${(value / 86400).toFixed(1)} d`;
}

export default async function SourceQualityPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const data = await readObserver<Quality>(`/v1/sources/${id}/quality`);
  const receipt = data?.poll.receipt;
  return (
    <main className="data-page">
      <header className="data-page-header">
        <div>
          <Link className="back-link" href="/sources">← Connected sources</Link>
          <span className="section-kicker">INGESTION / SOURCE QUALITY</span>
          <h1>{data?.repository ?? "Source quality"}</h1>
          <p>Persisted polling receipt, freshness and sampled observation lag. Not a measure of upstream completeness.</p>
        </div>
      </header>
      {!data ? <section className="data-empty-state">
        <h2>Source quality unavailable</h2>
        <p>The source may not be visible to your session, or its data service may be unavailable.</p>
      </section> : <>
        <p className="data-label">DATABASE SNAPSHOT: {date(data.as_of)}</p>
        <section className="source-overview-row">
          <article className="source-overview-card"><span className="data-label">POLL FRESHNESS</span>
            <strong>{data.freshness.status.replaceAll("_", " ")}</strong>
            <small>Completed poll age: {duration(data.freshness.age_seconds)}</small>
          </article>
          <article className="source-overview-card"><span className="data-label">P50 EVENT LAG</span>
            <strong>{duration(data.lag.p50_seconds)}</strong><small>Nearest-rank percentile, visible sample</small>
          </article>
          <article className="source-overview-card"><span className="data-label">P95 EVENT LAG</span>
            <strong>{duration(data.lag.p95_seconds)}</strong><small>Event time to persisted observation time</small>
          </article>
        </section>
        <section className="panel">
          <div className="panel-heading"><div><span className="section-kicker">LAST COMPLETED POLL</span><h2>Collection receipt</h2></div><span className="sync-state">{data.poll.status.replaceAll("_", " ")}</span></div>
          <p>Sync state: {data.sync_status}. Last completed: {date(data.freshness.last_completed_at)}.</p>
          <p>Poll interval: {duration(data.freshness.sync_interval_seconds)}. Stale threshold: {duration(data.freshness.stale_after_seconds)} (twice the configured interval, not a production SLO).</p>
          {data.freshness.retry_after_at && <p>Retry not before: {date(data.freshness.retry_after_at)}.</p>}
          {receipt ? <>
            <section className="source-overview-row">
              <article className="source-overview-card"><span className="data-label">FETCHED</span><strong>{receipt.fetched}</strong></article>
              <article className="source-overview-card"><span className="data-label">INSERTED</span><strong>{receipt.inserted}</strong></article>
              <article className="source-overview-card"><span className="data-label">DUPLICATES</span><strong>{receipt.duplicates}</strong><small>{receipt.duplicate_fraction === null ? "No denominator" : `${(receipt.duplicate_fraction * 100).toFixed(1)}% of fetched records`}</small></article>
            </section>
            <dl>{Object.entries(receipt.collection_counts).map(([collection, count]) =>
              <div className="world-claim-meta" key={collection}><dt>{collection.replaceAll("_", " ")}</dt><dd>{count}</dd></div>)}</dl>
            <p className="data-label">Cursor schema v{receipt.schema_version} · count and timestamp checks passed</p>
          </> : <p>No valid receipt for this completed poll. Counts are unavailable, not zero.</p>}
        </section>
        <section className="panel">
          <div className="panel-heading"><div><span className="section-kicker">PERSISTED EVIDENCE</span><h2>Lag sample</h2></div></div>
          <p>Latest {data.lag.sample_size} visible accepted observations, bounded to {data.lag.sample_limit}{data.lag.sample_truncated ? " (more records exist)" : ""}.</p>
          <dl>
            <div className="world-claim-meta"><dt>Valid event-to-observation time</dt><dd>{data.lag.valid_lag_count}</dd></div>
            <div className="world-claim-meta"><dt>Missing event time</dt><dd>{data.lag.missing_event_time_count}</dd></div>
            <div className="world-claim-meta"><dt>Invalid or future timestamp</dt><dd>{data.lag.invalid_time_count}</dd></div>
          </dl>
          <p>Missing and invalid timestamps are excluded from the percentiles. This recent-record sample is not a full historical population; upstream loss, parse errors and external schema drift have not been measured.</p>
        </section>
      </>}
    </main>
  );
}
