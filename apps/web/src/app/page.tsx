import Link from "next/link";
import { Icon } from "@/components/icon";
import { readObserver } from "@/lib/observer-read";

type Overview = {
  sources_configured: number;
  sources_synced: number;
  sources_waiting_for_credential: number;
  observations: number;
  opportunities_pending: number;
  primary_source_name?: string | null;
  primary_source_status?: string | null;
  primary_source_sync_status?: string | null;
};

export default async function HomePage() {
  const overview = await readObserver<Overview>("/v1/overview");
  const coverage = overview && overview.sources_configured > 0 && overview.sources_synced <= overview.sources_configured
    ? Math.floor(100 * overview.sources_synced / overview.sources_configured) : null;
  const sourceState = overview?.primary_source_status === "active"
    ? overview.primary_source_sync_status : overview?.primary_source_status;

  return (
    <main className="data-page overview-page">
      <header className="data-page-header">
        <div>
          <h1>Workspace overview</h1>
          <p><Icon name="shield" size={16} /> Read-only (R0) · No write access</p>
        </div>
        <Link className="primary-action" href="/missions">Open missions <Icon name="arrow" /></Link>
      </header>
      {!overview && <p className="overview-unavailable" role="status">Workspace data unavailable. Check your session and the API connection, then reload.</p>}

      <div className="overview-grid">
        <section className="panel source-panel">
          <div className="panel-heading">
            <h2>Source sync</h2>
            <Link className="panel-link" href="/sources">View sources <Icon name="arrow" size={16} /></Link>
          </div>
          <div className="sync-body">
            <div className="sync-dial">
              <svg aria-hidden="true" viewBox="0 0 100 100" fill="none" strokeWidth="6" strokeLinecap="round">
                <circle cx="50" cy="50" r="43" pathLength="100" stroke="var(--line)" strokeDasharray="75 100" />
                {coverage !== null && coverage > 0 && <circle cx="50" cy="50" r="43" pathLength="100" stroke="var(--accent)" strokeDasharray={`${0.75 * coverage} 100`} />}
              </svg>
              <strong>{coverage === null ? "—" : `${coverage}%`}</strong>
              <span>{overview?.sources_configured === 0 ? "No active sources" : coverage === null ? "Unavailable" : "Synced"}</span>
            </div>
            <dl>
              <div><dt>Active sources</dt><dd>{overview?.sources_configured ?? "—"}</dd></div>
              <div><dt>Synced at least once</dt><dd>{overview?.sources_synced ?? "—"}</dd></div>
              {overview && overview.sources_waiting_for_credential > 0 && (
                <div><dt>Awaiting credentials (local)</dt><dd>{overview.sources_waiting_for_credential}</dd></div>
              )}
            </dl>
          </div>
          <div className="primary-source">
            <Icon name="network" size={21} />
            <div><small>Primary GitHub source</small><strong>{overview ? overview.primary_source_name ?? "No visible source" : "Unavailable"}</strong></div>
            {sourceState && <span className={`sync-state sync-state-${sourceState}`}>{sourceState.replaceAll("_", " ")}</span>}
          </div>
        </section>
        <Link className="panel metric-card" href="/evidence">
          <span className="overview-icon"><Icon name="file" size={23} /></span>
          <h2>Observations</h2>
          <strong>{overview?.observations ?? "—"}</strong>
          <span className="panel-link">Inspect evidence <Icon name="arrow" size={16} /></span>
        </Link>
        <Link className="panel metric-card review-card" href="/opportunities">
          <span className="overview-icon"><Icon name="sparkles" size={23} /></span>
          <h2>Pending opportunities</h2>
          <strong>{overview?.opportunities_pending ?? "—"}</strong>
          <span className="panel-link">Review inbox <Icon name="arrow" size={16} /></span>
        </Link>
      </div>

      <h2 className="shortcut-heading">Execution</h2>
      <nav className="panel shortcuts" aria-label="Execution shortcuts">
        <Link href="/goals"><Icon name="target" size={22} /><span>Goals<small>Set targets and constraints</small></span><Icon name="arrow" /></Link>
        <Link href="/portfolio"><Icon name="activity" size={22} /><span>Portfolio<small>Check scheduling and capacity</small></span><Icon name="arrow" /></Link>
        <Link href="/approvals"><Icon name="shield" size={22} /><span>Approvals<small>Review requested actions</small></span><Icon name="arrow" /></Link>
      </nav>
    </main>
  );
}
