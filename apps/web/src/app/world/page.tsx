import Link from "next/link";

export const dynamic = "force-dynamic";

type Asset = {
  id: string;
  asset_type: string;
  name: string;
  canonical_ref: string;
  status: string;
  metadata: {
    default_branch?: string | null;
    language?: string | null;
    private?: boolean;
    archived?: boolean;
    fork?: boolean;
    last_observed_at?: string;
  };
  observation_count: number;
  active_claim_count: number;
  source: {
    provider: string;
    external_id: string;
    access_mode: string;
    status: string;
    sync_status: string;
    last_sync_completed_at: string | null;
    last_error_code: string | null;
  } | null;
};

type Claim = {
  id: string;
  asset_id: string;
  asset_name: string;
  subject_ref: string;
  predicate: string;
  object_value: unknown;
  confidence: number;
  status: string;
  first_seen_at: string;
  last_seen_at: string;
  evidence_count: number;
  evidence: {
    observation_id: string;
    event_type: string;
    title: string;
    external_url: string | null;
    occurred_at: string | null;
    observed_at: string;
    payload_digest: string | null;
    evidence_role: string;
  }[];
};

async function loadWorld(): Promise<{ assets: Asset[]; claims: Claim[] } | null> {
  const apiBaseUrl = process.env.AEO_API_INTERNAL_URL ?? "http://127.0.0.1:8100";
  try {
    const [assetsResponse, claimsResponse] = await Promise.all([
      fetch(new URL("/v1/world/assets?limit=100", apiBaseUrl), {
        cache: "no-store",
        signal: AbortSignal.timeout(4_000),
      }),
      fetch(new URL("/v1/world/claims?limit=100", apiBaseUrl), {
        cache: "no-store",
        signal: AbortSignal.timeout(4_000),
      }),
    ]);
    if (!assetsResponse.ok || !claimsResponse.ok) return null;
    const [assetsBody, claimsBody] = await Promise.all([
      assetsResponse.json(),
      claimsResponse.json(),
    ]);
    return { assets: assetsBody.assets as Asset[], claims: claimsBody.claims as Claim[] };
  } catch {
    return null;
  }
}

function formatDate(value: string | null | undefined): string {
  if (!value) return "Not observed";
  return new Intl.DateTimeFormat("en", { dateStyle: "medium", timeStyle: "short" }).format(
    new Date(value),
  );
}

function displayValue(value: unknown): string {
  if (value === null) return "null";
  if (typeof value === "string") return value;
  return JSON.stringify(value);
}

export default async function WorldPage() {
  const world = await loadWorld();
  const claims = world?.claims ?? [];
  const evidenceCount = claims.reduce((total, claim) => total + claim.evidence_count, 0);

  return (
    <main className="data-page">
      <header className="data-page-header">
        <div>
          <Link className="back-link" href="/">← AEO workspace</Link>
          <span className="section-kicker">WORLD MODEL / INVENTORY & PROVENANCE</span>
          <h1>Engineering world</h1>
          <p>Repository assets and source-backed claims currently known to AEO. Every claim links back to the observation that supports it.</p>
        </div>
        <Link className="secondary-action" href="/evidence">Inspect raw evidence →</Link>
      </header>

      {!world ? (
        <section className="data-empty-state">
          <h2>World model unavailable</h2>
          <p>Start the local API and database, then reload this page.</p>
        </section>
      ) : (
        <>
          <section className="source-overview-row">
            <div className="source-overview-card">
              <span className="data-label">REGISTERED ASSETS</span>
              <strong>{world.assets.length}</strong>
              <small>Repository inventory in this workspace</small>
            </div>
            <div className="source-overview-card">
              <span className="data-label">ACTIVE CLAIMS</span>
              <strong>{claims.length}</strong>
              <small>Current source-backed repository facts</small>
            </div>
            <div className="source-overview-card">
              <span className="data-label">EVIDENCE LINKS</span>
              <strong>{evidenceCount}</strong>
              <small>Claim-to-observation provenance records</small>
            </div>
          </section>

          <section className="world-layout">
            <div>
              <div className="data-section-heading world-section-heading">
                <div><span className="section-kicker">INVENTORY</span><h2>Known assets</h2></div>
              </div>
              <div className="world-asset-list">
                {world.assets.map((asset) => (
                  <article className="world-asset-card" key={asset.id}>
                    <div className="world-asset-top">
                      <span className="source-github-mark">GH</span>
                      <span className="sync-state sync-state-idle">{asset.status}</span>
                    </div>
                    <h3>{asset.name}</h3>
                    <a className="world-asset-ref" href={asset.canonical_ref} rel="noreferrer" target="_blank">{asset.canonical_ref} ↗</a>
                    <div className="world-asset-facts">
                      <span>{asset.metadata.language ?? "Language unknown"}</span>
                      <span>Default branch: {asset.metadata.default_branch ?? "None"}</span>
                      <span>{asset.metadata.private === undefined ? "Visibility unknown" : asset.metadata.private ? "Private" : "Public"}</span>
                      {asset.metadata.archived ? <span>Archived</span> : null}
                      {asset.metadata.fork ? <span>Fork</span> : null}
                    </div>
                    <div className="world-asset-footer">
                      <span>{asset.observation_count} observations</span>
                      <span>{asset.active_claim_count} active claims</span>
                    </div>
                    <small className="world-asset-updated">Last observed: {formatDate(asset.metadata.last_observed_at)}</small>
                  </article>
                ))}
                {world.assets.length === 0 ? <div className="data-empty-state"><h2>No assets registered</h2><p>Sync a GitHub source to populate the repository inventory.</p></div> : null}
              </div>
            </div>

            <div>
              <div className="data-section-heading world-section-heading">
                <div><span className="section-kicker">EPISTEMIC STATE</span><h2>Current claims</h2></div>
              </div>
              <div className="world-claim-list">
                {claims.map((claim) => (
                  <article className="world-claim-card" key={claim.id}>
                    <div className="world-claim-top">
                      <span>{claim.asset_name}</span>
                      <span className="opportunity-status opportunity-status-accepted">{claim.status}</span>
                    </div>
                    <h3>{claim.predicate}</h3>
                    <div className="world-claim-value">{displayValue(claim.object_value)}</div>
                    <div className="world-claim-meta">
                      <span>Observed {formatDate(claim.last_seen_at)}</span>
                      <span>{claim.evidence_count} evidence</span>
                    </div>
                    <div className="world-claim-evidence">
                      {claim.evidence.map((evidence) => (
                        <div className="world-evidence-row" key={evidence.observation_id}>
                          <div><strong>{evidence.event_type}</strong><span>{evidence.title}</span></div>
                          {evidence.external_url ? <a href={evidence.external_url} rel="noreferrer" target="_blank">Source ↗</a> : null}
                        </div>
                      ))}
                      {claim.evidence_count > claim.evidence.length ? <small>Showing {claim.evidence.length} of {claim.evidence_count} evidence links.</small> : null}
                    </div>
                  </article>
                ))}
                {claims.length === 0 ? <div className="data-empty-state"><h2>No claims materialized</h2><p>Run a repository sync to create source-backed inventory claims.</p></div> : null}
              </div>
            </div>
          </section>
        </>
      )}
    </main>
  );
}
