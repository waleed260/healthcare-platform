"use client";

import { useCallback, useEffect, useState } from "react";
import { api, errorMessage, label, money, post } from "../_lib/client";

type Overview = {
  clinics: { by_status: Record<string, number>; total: number; onboarded_30d: number };
  subscriptions: { active: number; trialing: number; past_due: number; cancelled: number; mrr_minor: number; overdue_minor: number; renewals_30d: number; trials_ending_14d: number };
  plans: { code: string; clinics: number }[];
  modules: { code: string; clinics: number }[];
  open_upgrade_requests: number;
  client_health: { checked: number; at_risk: { clinic_id: string; name: string; last_login_at: string | null; active_users: number; appointments_30d: number; risks: string[] }[] };
};
type UpgradeRow = { id: string; clinic_name: string; kind: string; target_code: string; message: string | null; status: string; created_at: string };

export default function PlatformOverview() {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [requests, setRequests] = useState<UpgradeRow[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [summary, pending] = await Promise.all([api<Overview>("/api/v1/admin/overview"), api<UpgradeRow[]>("/api/v1/admin/upgrade-requests?status=pending")]);
      setOverview(summary);
      setRequests(pending ?? []);
    } catch (reason) {
      setError(errorMessage(reason, "The business overview could not be loaded."));
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  async function decide(id: string, decision: "approve" | "decline") {
    const note = decision === "decline" ? window.prompt("Reason for declining (shown to the clinic)") : null;
    if (decision === "decline" && !note) return;
    setBusy(id);
    try {
      await post(`/api/v1/admin/upgrade-requests/${id}/decide`, { decision, note });
      await load();
    } catch (reason) {
      setError(errorMessage(reason, "The decision could not be saved."));
    } finally {
      setBusy(null);
    }
  }

  const subs = overview?.subscriptions;
  return <div className="inv-stack" id="business" aria-label="Business overview">
    <section className="inv-panel">
      <div className="surface-card-heading">
        <div><p className="eyebrow">BUSINESS</p><h2>Clients, revenue and upgrades</h2></div>
        <button className="button button-secondary" type="button" onClick={() => void load()}>Refresh <span>↻</span></button>
      </div>
      {error && <div className="workspace-alert" role="alert"><strong>{error}</strong></div>}
      {overview && subs && <div className="inv-stats admin-stat-grid">
        <div className="inv-stat is-dark"><p className="eyebrow">CLIENTS</p><strong>{overview.clinics.total}</strong><small>{overview.clinics.by_status.active ?? 0} active · {overview.clinics.by_status.suspended ?? 0} suspended · +{overview.clinics.onboarded_30d} in 30d</small></div>
        <div className="inv-stat"><p className="eyebrow">MRR</p><strong>{money(subs.mrr_minor)}</strong><small>ARR {money(subs.mrr_minor * 12)}</small></div>
        <div className="inv-stat"><p className="eyebrow">OVERDUE</p><strong>{money(subs.overdue_minor)}</strong><small>{subs.past_due} past due</small></div>
        <div className="inv-stat"><p className="eyebrow">RENEWALS · 30D</p><strong>{subs.renewals_30d}</strong><small>{subs.trialing} trials · {subs.trials_ending_14d} ending soon</small></div>
      </div>}
    </section>

    {overview && <div className="admin-columns">
      <section className="inv-panel">
        <div className="surface-card-heading"><div><p className="eyebrow">PLANS</p><h2>Clinics per plan</h2></div><span className="inv-count">{overview.plans.length} PLANS</span></div>
        {overview.plans.length === 0 ? <div className="inv-empty"><strong>No plan usage yet</strong><span>Assign a plan to a clinic to see adoption here.</span></div>
          : <div className="inv-list">
            {overview.plans.map((row) => <article className="inv-row" key={row.code}>
              <div className="inv-mark">{row.code.slice(0, 2).toUpperCase()}</div>
              <div className="inv-main"><div className="inv-title"><h3>{label(row.code)}</h3></div><small className="inv-sub">{row.code}</small></div>
              <div className="inv-row-end"><div className="inv-actions"><strong>{row.clinics}</strong><small className="inv-sub">clinics</small></div></div>
            </article>)}
          </div>}
      </section>

      <section className="inv-panel">
        <div className="surface-card-heading"><div><p className="eyebrow">SPECIALTY ADOPTION</p><h2>Modules in use</h2></div><span className="inv-count">{overview.modules.length} MODULES</span></div>
        {overview.modules.length === 0 ? <div className="inv-empty"><strong>None enabled yet</strong><span>Clinics can enable modules from their Manage page.</span></div>
          : <div className="inv-list">
            {overview.modules.map((row) => <article className="inv-row" key={row.code}>
              <div className="inv-mark">{row.code.slice(0, 2).toUpperCase()}</div>
              <div className="inv-main"><div className="inv-title"><h3>{label(row.code)}</h3></div><small className="inv-sub">{row.code}</small></div>
              <div className="inv-row-end"><div className="inv-actions"><strong>{row.clinics}</strong><small className="inv-sub">clinics</small></div></div>
            </article>)}
          </div>}
      </section>
    </div>}

    {overview && <section className="inv-panel">
      <div className="surface-card-heading">
        <div><p className="eyebrow">UPGRADE REQUESTS</p><h2>{overview.open_upgrade_requests} open</h2></div>
      </div>
      {requests.length === 0 ? <div className="inv-empty"><strong>No pending requests</strong><span>Clinics ask for locked specialties from their Manage page.</span></div>
        : <div className="inv-list">
          {requests.map((item) => <article className="inv-row" key={item.id}>
            <div className="inv-mark">↑</div>
            <div className="inv-main">
              <div className="inv-title"><h3>{item.clinic_name}</h3></div>
              <div className="inv-tags"><span className="inv-tag">{label(item.kind)}</span><span className="inv-tag">{item.target_code}</span></div>
              {item.message && <small className="inv-sub">{item.message}</small>}
              <small className="inv-sub">{new Date(item.created_at).toLocaleString()}</small>
            </div>
            <div className="inv-row-end">
              <div className="inv-actions">
                <button className="button button-primary" disabled={busy === item.id} onClick={() => void decide(item.id, "approve")}>Approve</button>
                <button className="text-control" disabled={busy === item.id} onClick={() => void decide(item.id, "decline")}>Decline</button>
              </div>
            </div>
          </article>)}
        </div>}
    </section>}

    {overview && <section className="inv-panel">
      <div className="surface-card-heading">
        <div><p className="eyebrow">CLIENT HEALTH</p><h2>{overview.client_health.at_risk.length} at risk of {overview.client_health.checked}</h2></div>
      </div>
      {overview.client_health.at_risk.length === 0 ? <div className="inv-empty"><strong>No risk signals</strong><span>Every checked clinic has recent logins and appointments.</span></div>
        : <div className="inv-list">
          {overview.client_health.at_risk.map((item) => <article className="inv-row" key={item.clinic_id}>
            <div className="inv-mark">!</div>
            <div className="inv-main">
              <div className="inv-title"><h3>{item.name}</h3></div>
              <div className="inv-tags">{item.risks.map((risk) => <span className="inv-tag" key={risk}>{label(risk)}</span>)}</div>
              <small className="inv-sub">{item.last_login_at ? `Last login ${new Date(item.last_login_at).toLocaleDateString()}` : "Never logged in"} · {item.active_users} users · {item.appointments_30d} appointments / 30d</small>
            </div>
          </article>)}
        </div>}
    </section>}
  </div>;
}
