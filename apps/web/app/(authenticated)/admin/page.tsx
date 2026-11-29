"use client";

import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import { api, errorMessage, label, post, writeHeaders } from "../_lib/client";
import { useToast } from "../_lib/toast";
import { useConfirm } from "../_lib/confirm";
import Drawer from "../_lib/drawer";
import PlatformOverview from "./platform-overview";
import SignupRequests from "./signup-requests";

type Clinic = { id: string; name: string; slug: string; status: string; timezone: string; locale: string; version: number; created_at: string; updated_at: string; subscription_status: string | null; renewal_at: string | null; subscription_ends_at: string | null; plan_name: string | null; plan_code: string | null };
type Metrics = { http: Record<string, unknown>; database_pool: { size: number; checked_out: number; overflow: number }; background_jobs: { queued: number; running: number; failed: number; oldest_queued_at: string | null }; telemetry: { appointments: Record<string, number>; booking: Record<string, number | null>; scan_backlog: number; storage_failures: number; publish_failures: number }; billing: Record<string, number> };
type AuditRow = { id: string; action: string; entity_type: string; outcome: string; request_id: string; created_at: string };
type SupportRow = { id: string; clinic_id: string; requested_by_user_id: string; approved_by_user_id: string; reason: string; permissions: Record<string, boolean>; starts_at: string; expires_at: string; revoked_at: string | null };
type Plan = { id: string; code: string; name: string; active: boolean; created_at: string; limits: Record<string, { limit_value: number; enabled: boolean }> };
type Announcement = { id: string; title: string; body: string; severity: string; starts_at: string; ends_at: string | null; created_at: string };
type Session = { is_platform_admin?: boolean };
type ClinicOverview = {
  clinic: { id: string; name: string; status: string };
  accounts: { active_users: number; total_users: number; last_login_at: string | null };
  activity: { appointments_total: number; appointments_30d: number; patients_total: number };
  modules: string[];
};

type Tab = "clinics" | "signups" | "metrics" | "support" | "audit" | "plans" | "announcements" | "business";

// A single malformed/missing date must not throw ("Invalid time value") and
// white-screen the whole admin panel, so fall back to an em dash.
function date(value: string): string {
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "—" : new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(parsed);
}
function shortDate(value: string): string {
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "—" : new Intl.DateTimeFormat(undefined, { dateStyle: "short" }).format(parsed);
}

export default function AdminPage() {
  const [tab, setTab] = useState<Tab>("clinics");
  const [clinics, setClinics] = useState<Clinic[]>([]);
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [support, setSupport] = useState<SupportRow[]>([]);
  const [audit, setAudit] = useState<AuditRow[]>([]);
  const [plans, setPlans] = useState<Plan[]>([]);
  const [announcements, setAnnouncements] = useState<Announcement[]>([]);
  const [isAdmin, setIsAdmin] = useState(false);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [clinicDrawer, setClinicDrawer] = useState<Clinic | null>(null);
  const [clinicOverview, setClinicOverview] = useState<ClinicOverview | null>(null);
  const [announcementForm, setAnnouncementForm] = useState(false);
  const [auditFilter, setAuditFilter] = useState("");

  const [annTitle, setAnnTitle] = useState("");
  const [annBody, setAnnBody] = useState("");
  const [annSeverity, setAnnSeverity] = useState("info");

  const toast = useToast();
  const confirm = useConfirm();

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      let session: Session | null = null;
      try {
        session = await api<Session>("/api/v1/auth/me");
      } catch {
        setError("Could not verify your session. Try signing in again.");
        setLoading(false);
        return;
      }
      if (!session?.is_platform_admin) {
        setError("Platform administrator access is required.");
        setLoading(false);
        return;
      }
      setIsAdmin(true);
      const [clinicData, metricsData, supportData, auditData, planData, announcementData] = await Promise.all([
        api<Clinic[]>("/api/v1/admin/clinics?limit=50").catch(() => [] as Clinic[]),
        api<Metrics>("/api/v1/admin/metrics").catch(() => null),
        api<SupportRow[]>("/api/v1/admin/support-access").catch(() => [] as SupportRow[]),
        api<AuditRow[]>("/api/v1/admin/audit?limit=50").catch(() => [] as AuditRow[]),
        api<Plan[]>("/api/v1/admin/plans?limit=50").catch(() => [] as Plan[]),
        api<Announcement[]>("/api/v1/admin/announcements?limit=50").catch(() => [] as Announcement[]),
      ]);
      setClinics(Array.isArray(clinicData) ? clinicData : []);
      setMetrics(metricsData ?? null);
      setSupport(Array.isArray(supportData) ? supportData : []);
      setAudit(Array.isArray(auditData) ? auditData : []);
      setPlans(Array.isArray(planData) ? planData : []);
      setAnnouncements(Array.isArray(announcementData) ? announcementData : []);
    } catch (reason) {
      setError(errorMessage(reason, "The admin console could not be loaded."));
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  useEffect(() => {
    if (!clinicDrawer) { setClinicOverview(null); return; }
    let active = true;
    setClinicOverview(null);
    void api<ClinicOverview>(`/api/v1/admin/clinics/${clinicDrawer.id}/overview`)
      .then((d) => { if (active) setClinicOverview(d); })
      .catch(() => { /* overview is best-effort; the drawer still shows identity + controls */ });
    return () => { active = false; };
  }, [clinicDrawer]);

  async function clinicLifecycle(clinic: Clinic, action: "suspend" | "reactivate") {
    const ok = await confirm({ title: `${action === "suspend" ? "Suspend" : "Reactivate"} ${clinic.name}`, message: action === "suspend" ? "All active sessions will be revoked and booking tokens invalidated." : "The clinic will be reactivated and users can sign in again.", confirmLabel: label(action), danger: action === "suspend" });
    if (!ok) return;
    setBusy(true);
    try {
      await post(`/api/v1/admin/clinics/${clinic.id}/lifecycle`, { action, expected_version: clinic.version, reason: `Platform admin ${action}` });
      toast.success(`Clinic ${action === "suspend" ? "suspended" : "reactivated"}.`);
      setClinicDrawer(null);
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, `The clinic could not be ${action}ed.`));
    } finally {
      setBusy(false);
    }
  }

  async function revokeSupport(id: string) {
    const ok = await confirm({ message: "Revoke this support access session immediately?", danger: true, confirmLabel: "Revoke" });
    if (!ok) return;
    setBusy(true);
    try {
      await api(`/api/v1/admin/support-access/${id}/revoke`, { method: "POST", headers: writeHeaders() });
      toast.success("Support access revoked.");
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The support session could not be revoked."));
    } finally {
      setBusy(false);
    }
  }

  async function createAnnouncement(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    try {
      await post("/api/v1/admin/announcements", { title: annTitle.trim(), body: annBody.trim(), severity: annSeverity });
      setAnnTitle("");
      setAnnBody("");
      setAnnouncementForm(false);
      toast.success("Announcement published.");
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The announcement could not be created."));
    } finally {
      setBusy(false);
    }
  }

  const filteredClinics = useMemo(() => {
    if (!search) return clinics;
    const q = search.toLowerCase();
    return clinics.filter((c) => c.name.toLowerCase().includes(q) || c.slug.toLowerCase().includes(q));
  }, [clinics, search]);

  const filteredAudit = useMemo(() => {
    if (!auditFilter) return audit;
    const q = auditFilter.toLowerCase();
    return audit.filter((a) => a.action.toLowerCase().includes(q) || a.entity_type.toLowerCase().includes(q));
  }, [audit, auditFilter]);

  const activeSessions = support.filter((s) => !s.revoked_at && new Date(s.expires_at) > new Date());

  if (!isAdmin && !loading) {
    return <main className="workspace-page">
      <div className="workspace-page-header"><div><p className="eyebrow">PLATFORM</p><h1>Access <em>restricted.</em></h1><p className="workspace-page-intro">You need platform administrator privileges to view this console.</p></div></div>
    </main>;
  }

  const tabs: { key: Tab; label: string; count?: number }[] = [
    { key: "clinics", label: "Clinics", count: clinics.length },
    { key: "signups", label: "Signups" },
    { key: "metrics", label: "Metrics" },
    { key: "support", label: "Support", count: activeSessions.length },
    { key: "audit", label: "Audit", count: audit.length },
    { key: "plans", label: "Plans", count: plans.length },
    { key: "announcements", label: "Announcements", count: announcements.length },
    { key: "business", label: "Business" },
  ];
  return <main className="workspace-page admin-page">
    <div className="workspace-page-header platform-owner-header">
      <div>
        <p className="eyebrow">PLATFORM OWNER · DEVELOPER CONSOLE</p>
        <h1>Developer <em>Console</em></h1>
        <p className="workspace-page-intro">Operating the care/fully SaaS. Every clinic is an isolated tenant — this console manages clients and subscriptions, not their clinical data.</p>
      </div>
      <div className="header-actions">
        <span className="platform-owner-badge">PLATFORM OWNER</span>
        <button className="button button-secondary" onClick={() => void load()} disabled={loading}>Refresh <span>↻</span></button>
      </div>
    </div>

    {error && <div className="workspace-alert" role="alert"><strong>{error}</strong><button className="ghost-button" onClick={() => void load()}>Try again <span>→</span></button></div>}
    {loading && <div className="inv-empty" role="status"><strong>Loading platform console</strong><span>Aggregating cross-tenant metrics…</span></div>}

    {isAdmin && !loading && <>
      {/* Metrics hero */}
      {metrics && <div className="inv-stats admin-metrics-hero">
        <div className="inv-stat is-dark"><p className="eyebrow">TENANTS</p><strong>{clinics.length}</strong><small>{clinics.filter((c) => c.status === "active").length} active · {clinics.filter((c) => c.status === "suspended").length} suspended</small></div>
        <div className="inv-stat"><p className="eyebrow">APPOINTMENTS</p><strong>{metrics.telemetry?.appointments?.total ?? 0}</strong><small>{metrics.telemetry?.appointments?.completed ?? 0} completed · {metrics.telemetry?.appointments?.cancelled ?? 0} cancelled</small></div>
        <div className={`inv-stat ${(metrics.background_jobs?.failed ?? 0) > 0 ? "is-alert" : ""}`}><p className="eyebrow">BACKGROUND JOBS</p><strong>{(metrics.background_jobs?.queued ?? 0) + (metrics.background_jobs?.running ?? 0)}</strong><small>{metrics.background_jobs?.queued ?? 0} queued · {metrics.background_jobs?.failed ?? 0} failed</small></div>
      </div>}

      {/* Tab bar */}
      <div className="inv-tabs admin-console-tabs" role="tablist">
        {tabs.map((t) => <button key={t.key} role="tab" aria-selected={tab === t.key} onClick={() => setTab(t.key)}>
          <span>{t.label}</span>{t.count !== undefined && <b>{t.count}</b>}
        </button>)}
      </div>

      {/* === Clinics tab === */}
      {tab === "clinics" && <section className="inv-panel">
        <div className="surface-card-heading">
          <div><p className="eyebrow">TENANT LIST</p><h2>Registered clinics</h2></div>
          <div className="inv-toolbar-end">
            <div className="inv-search"><input type="search" className="admin-search-input" placeholder="Search clinics…" value={search} onChange={(e) => setSearch(e.target.value)} /></div>
          </div>
        </div>
        {filteredClinics.length === 0 ? <div className="inv-empty"><strong>{search ? "No matching clinics" : "No clinics registered"}</strong><span>Tenants appear here after onboarding.</span></div>
          : <div className="inv-list">
            {filteredClinics.map((clinic) => <article className="inv-row is-clickable admin-clinic-row" key={clinic.id} onClick={() => setClinicDrawer(clinic)}>
              <div className="inv-mark">{clinic.name.slice(0, 2).toUpperCase()}</div>
              <div className="inv-main">
                <div className="inv-title"><h3>{clinic.name}</h3></div>
                <div className="inv-tags">
                  <span className="inv-tag">{clinic.slug}</span>
                  <span className="inv-tag">{clinic.timezone}</span>
                  {clinic.plan_name && <span className="inv-tag">{clinic.plan_name}</span>}
                </div>
                <small className="inv-sub">Created {shortDate(clinic.created_at)}{clinic.subscription_status ? ` · Subscription: ${label(clinic.subscription_status)}` : " · No subscription"}</small>
              </div>
              <div className="inv-row-end">
                <div className="inv-actions">
                  <span className={`pipeline-status ${clinic.status === "active" ? "status-paid" : "status-void"}`}>{clinic.status.toUpperCase()}</span>
                </div>
              </div>
            </article>)}
          </div>}
      </section>}

      {/* === Metrics tab === */}
      {tab === "metrics" && metrics && <div className="inv-stack">
        <section className="inv-panel">
          <div className="surface-card-heading"><div><p className="eyebrow">DATABASE</p><h2>Connection pool</h2></div></div>
          <div className="inv-stats">
            <div className="inv-stat"><p className="eyebrow">POOL SIZE</p><strong>{metrics.database_pool?.size ?? 0}</strong><small>configured connections</small></div>
            <div className="inv-stat"><p className="eyebrow">CHECKED OUT</p><strong>{metrics.database_pool?.checked_out ?? 0}</strong><small>in use</small></div>
            <div className="inv-stat"><p className="eyebrow">OVERFLOW</p><strong>{metrics.database_pool?.overflow ?? 0}</strong><small>beyond pool</small></div>
          </div>
        </section>

        <section className="inv-panel">
          <div className="surface-card-heading"><div><p className="eyebrow">BILLING HEALTH</p><h2>Subscription status</h2></div></div>
          <div className="inv-stats admin-stat-grid">
            <div className="inv-stat"><p className="eyebrow">ACTIVE</p><strong>{metrics.billing?.active ?? 0}</strong><small>paying clinics</small></div>
            <div className="inv-stat"><p className="eyebrow">TRIALING</p><strong>{metrics.billing?.trialing ?? 0}</strong><small>in trial</small></div>
            <div className="inv-stat"><p className="eyebrow">PAST DUE</p><strong>{metrics.billing?.past_due ?? 0}</strong><small>overdue</small></div>
            <div className="inv-stat"><p className="eyebrow">CANCELLED</p><strong>{metrics.billing?.cancelled ?? 0}</strong><small>ended</small></div>
          </div>
        </section>

        <section className="inv-panel">
          <div className="surface-card-heading"><div><p className="eyebrow">CARE FLOW</p><h2>Appointments</h2></div></div>
          <div className="inv-stats admin-stat-grid">
            <div className="inv-stat"><p className="eyebrow">REQUESTED</p><strong>{metrics.telemetry?.appointments?.requested ?? 0}</strong><small>new requests</small></div>
            <div className="inv-stat"><p className="eyebrow">CONFIRMED</p><strong>{metrics.telemetry?.appointments?.confirmed ?? 0}</strong><small>scheduled</small></div>
            <div className="inv-stat"><p className="eyebrow">COMPLETED</p><strong>{metrics.telemetry?.appointments?.completed ?? 0}</strong><small>finished</small></div>
            <div className="inv-stat"><p className="eyebrow">CANCELLED</p><strong>{metrics.telemetry?.appointments?.cancelled ?? 0}</strong><small>cancelled</small></div>
          </div>
        </section>

        <section className="inv-panel">
          <div className="surface-card-heading"><div><p className="eyebrow">OPERATIONS</p><h2>Background health</h2></div></div>
          <div className="inv-stats admin-stat-grid">
            <div className="inv-stat"><p className="eyebrow">SCAN BACKLOG</p><strong>{metrics.telemetry?.scan_backlog ?? 0}</strong><small>pending scans</small></div>
            <div className="inv-stat"><p className="eyebrow">STORAGE FAILURES</p><strong>{metrics.telemetry?.storage_failures ?? 0}</strong><small>storage errors</small></div>
            <div className="inv-stat"><p className="eyebrow">PUBLISH FAILURES</p><strong>{metrics.telemetry?.publish_failures ?? 0}</strong><small>publish errors</small></div>
            <div className="inv-stat"><p className="eyebrow">NO SUBSCRIPTION</p><strong>{metrics.billing?.none ?? 0}</strong><small>unbilled clinics</small></div>
          </div>
        </section>
      </div>}

      {/* === Support tab === */}
      {tab === "support" && <section className="inv-panel">
        <div className="surface-card-heading">
          <div><p className="eyebrow">SUPPORT ACCESS</p><h2>Timed support sessions</h2></div>
          <span className="inv-count">{activeSessions.length} ACTIVE</span>
        </div>
        {support.length === 0 ? <div className="inv-empty"><strong>No support sessions</strong><span>Support access sessions appear here when created.</span></div>
          : <div className="inv-list">
            {support.map((item) => {
              const expired = new Date(item.expires_at) <= new Date();
              const revoked = !!item.revoked_at;
              const active = !expired && !revoked;
              return <article className="inv-row" key={item.id}>
                <div className="inv-mark">{active ? "●" : "○"}</div>
                <div className="inv-main">
                  <div className="inv-title"><h3>Clinic {item.clinic_id.slice(0, 8)}…</h3></div>
                  <p className="admin-row-note">{item.reason}</p>
                  <small className="inv-sub">{date(item.starts_at)} → {date(item.expires_at)}{revoked ? ` · Revoked ${date(item.revoked_at!)}` : ""}</small>
                </div>
                <div className="inv-row-end">
                  <div className="inv-actions">
                    <span className={`pipeline-status ${active ? "status-paid" : revoked ? "status-void" : "status-pending"}`}>{revoked ? "REVOKED" : expired ? "EXPIRED" : "ACTIVE"}</span>
                    {active && <button className="text-control" disabled={busy} onClick={() => void revokeSupport(item.id)}>Revoke</button>}
                  </div>
                </div>
              </article>;
            })}
          </div>}
      </section>}

      {/* === Audit tab === */}
      {tab === "audit" && <section className="inv-panel">
        <div className="surface-card-heading">
          <div><p className="eyebrow">PLATFORM AUDIT</p><h2>Global event log</h2></div>
          <div className="inv-search"><input type="search" className="admin-search-input" placeholder="Filter by action…" value={auditFilter} onChange={(e) => setAuditFilter(e.target.value)} /></div>
        </div>
        {filteredAudit.length === 0 ? <div className="inv-empty"><strong>{auditFilter ? "No matching events" : "No audit events"}</strong><span>Platform actions will be logged here.</span></div>
          : <div className="inv-list">
            {filteredAudit.map((item) => <article className="inv-row" key={item.id}>
              <div className="inv-mark">⊙</div>
              <div className="inv-main">
                <div className="inv-title"><h3>{item.action}</h3></div>
                <small className="inv-sub">{item.entity_type} · {item.outcome}</small>
                <small className="inv-sub">{date(item.created_at)}</small>
              </div>
              <div className="inv-row-end">
                <div className="inv-actions">
                  <span className={`pipeline-status ${item.outcome === "success" ? "status-paid" : "status-void"}`}>{item.outcome.toUpperCase()}</span>
                </div>
              </div>
            </article>)}
          </div>}
      </section>}

      {/* === Plans tab === */}
      {tab === "plans" && <section className="inv-panel">
        <div className="surface-card-heading">
          <div><p className="eyebrow">SUBSCRIPTION PLANS</p><h2>Available plans</h2></div>
          <span className="inv-count">{plans.length} PLANS</span>
        </div>
        {plans.length === 0 ? <div className="inv-empty"><strong>No plans configured</strong><span>Create plans to offer subscription tiers.</span></div>
          : <div className="inv-list">
            {plans.map((plan) => <article className="inv-row" key={plan.id}>
              <div className="inv-mark">{plan.code.slice(0, 2).toUpperCase()}</div>
              <div className="inv-main">
                <div className="inv-title"><h3>{plan.name}</h3></div>
                <small className="inv-sub">Code: {plan.code} · {Object.keys(plan.limits).length} feature limits</small>
                <small className="inv-sub">Created {shortDate(plan.created_at)}</small>
                {Object.keys(plan.limits).length > 0 && <div className="inv-tags" style={{ marginTop: 6 }}>
                  {Object.entries(plan.limits).map(([code, limit]) => <span key={code} className="inv-tag">{code}: {limit.limit_value}{!limit.enabled ? " (off)" : ""}</span>)}
                </div>}
              </div>
              <div className="inv-row-end">
                <div className="inv-actions">
                  <span className={`pipeline-status ${plan.active ? "status-paid" : "status-void"}`}>{plan.active ? "ACTIVE" : "INACTIVE"}</span>
                </div>
              </div>
            </article>)}
          </div>}
      </section>}

      {/* === Announcements tab === */}
      {tab === "announcements" && <section className="inv-panel">
        <div className="surface-card-heading">
          <div><p className="eyebrow">SYSTEM ANNOUNCEMENTS</p><h2>Broadcast messages</h2></div>
          <button className="button button-primary" onClick={() => setAnnouncementForm((v) => !v)}>{announcementForm ? "Cancel" : "New"} <span>{announcementForm ? "✕" : "＋"}</span></button>
        </div>

        {announcementForm && <form className="inv-form" onSubmit={(e) => void createAnnouncement(e)}>
          <div className="inv-form-head">
            <div><p className="eyebrow">NEW ANNOUNCEMENT</p><h3>Broadcast to every clinic.</h3><p>Announcements appear in the platform notice feed.</p></div>
          </div>
          <div className="inv-form-body">
            <div className="admin-field-grid">
              <label className="admin-field"><span>Title</span><input required value={annTitle} onChange={(e) => setAnnTitle(e.target.value)} placeholder="What should users know?" /></label>
              <label className="admin-field"><span>Severity</span>
                <select value={annSeverity} onChange={(e) => setAnnSeverity(e.target.value)}>
                  <option value="info">Info</option>
                  <option value="warning">Warning</option>
                  <option value="critical">Critical</option>
                </select>
              </label>
              <label className="admin-field admin-field-wide"><span>Body</span><textarea required value={annBody} onChange={(e) => setAnnBody(e.target.value)} rows={4} placeholder="Details about the announcement" /></label>
            </div>
          </div>
          <div className="inv-form-foot">
            <button className="button button-primary" type="submit" disabled={busy}>{busy ? "Publishing…" : "Publish announcement"} <span>↗</span></button>
          </div>
        </form>}

        {announcements.length === 0 && !announcementForm ? <div className="inv-empty"><strong>No announcements</strong><span>System-wide announcements appear here.</span></div>
          : <div className="inv-list">
            {announcements.map((item) => <article className="inv-row" key={item.id}>
              <div className="inv-mark">{item.severity === "critical" ? "⚠" : item.severity === "warning" ? "△" : "ⓘ"}</div>
              <div className="inv-main">
                <div className="inv-title"><h3>{item.title}</h3></div>
                <small className="inv-sub">{item.body.length > 120 ? `${item.body.slice(0, 120)}…` : item.body}</small>
                <small className="inv-sub">{date(item.starts_at)}{item.ends_at ? ` → ${date(item.ends_at)}` : " · No expiry"}</small>
              </div>
              <div className="inv-row-end">
                <div className="inv-actions">
                  <span className={`pipeline-status ${item.severity === "critical" ? "status-lost" : item.severity === "warning" ? "status-pending" : "status-paid"}`}>{item.severity.toUpperCase()}</span>
                </div>
              </div>
            </article>)}
          </div>}
      </section>}

      {tab === "signups" && <SignupRequests />}

      {tab === "business" && <PlatformOverview />}

      {/* Clinic detail drawer */}
      <Drawer open={!!clinicDrawer} onClose={() => setClinicDrawer(null)} title={clinicDrawer?.name ?? ""} subtitle={clinicDrawer?.slug}>
        {clinicDrawer && <div className="admin-drawer-body">
          <dl className="admin-facts">
            <div><dt>Status</dt><dd><span className={`pipeline-status admin-drawer-status ${clinicDrawer.status === "active" ? "status-paid" : "status-void"}`}>{clinicDrawer.status.toUpperCase()}</span></dd></div>
            <div><dt>Plan</dt><dd>{clinicDrawer.plan_name ?? "No plan"}</dd></div>
            <div><dt>Subscription</dt><dd>{clinicDrawer.subscription_status ? label(clinicDrawer.subscription_status) : "None"}</dd></div>
            {clinicDrawer.renewal_at && <div><dt>Renewal</dt><dd>{date(clinicDrawer.renewal_at)}</dd></div>}
            <div><dt>Timezone</dt><dd>{clinicDrawer.timezone}</dd></div>
            <div><dt>Locale</dt><dd>{clinicDrawer.locale}</dd></div>
            <div><dt>Created</dt><dd>{date(clinicDrawer.created_at)}</dd></div>
            <div><dt>Updated</dt><dd>{date(clinicDrawer.updated_at)}</dd></div>
            <div><dt>Version</dt><dd className="admin-fact-mono">v{clinicDrawer.version}</dd></div>
            <div><dt>Clinic ID</dt><dd className="admin-fact-mono">{clinicDrawer.id}</dd></div>
          </dl>
          <div className="admin-drawer-overview">
            <p className="eyebrow">PLATFORM OVERVIEW · ACCOUNTS &amp; ACTIVITY</p>
            {!clinicOverview ? <small className="muted-mono">Loading usage…</small> : <>
              <div className="admin-drawer-stats">
                <div className="inv-stat"><p className="eyebrow">ACTIVE USERS</p><strong>{clinicOverview.accounts.active_users}</strong><small>of {clinicOverview.accounts.total_users} total</small></div>
                <div className="inv-stat"><p className="eyebrow">APPOINTMENTS / 30D</p><strong>{clinicOverview.activity.appointments_30d}</strong><small>{clinicOverview.activity.appointments_total} total</small></div>
                <div className="inv-stat"><p className="eyebrow">PATIENTS</p><strong>{clinicOverview.activity.patients_total}</strong><small>registered</small></div>
                <div className="inv-stat"><p className="eyebrow">ALL TIME</p><strong>{clinicOverview.activity.appointments_total}</strong><small>appointments</small></div>
              </div>
              <p className="muted-mono">{clinicOverview.accounts.last_login_at ? `Last login ${date(clinicOverview.accounts.last_login_at)}` : "No logins yet"} · {clinicOverview.modules.length ? `Modules: ${clinicOverview.modules.map(label).join(", ")}` : "No specialty modules enabled"}</p>
            </>}
          </div>
          {clinicDrawer.status === "active"
            ? <section className="admin-drawer-panel admin-drawer-panel-danger">
                <h3>Suspend clinic <span>revokes access</span></h3>
                <p className="admin-hint">Every active session is revoked and booking tokens are invalidated. The tenant keeps its data and can be reactivated later.</p>
                <button className="button button-danger admin-drawer-cta" disabled={busy} onClick={() => void clinicLifecycle(clinicDrawer, "suspend")}>Suspend clinic</button>
              </section>
            : <section className="admin-drawer-panel admin-drawer-panel-good">
                <h3>Reactivate clinic <span>restores access</span></h3>
                <p className="admin-hint">Users can sign in again immediately. Suspension reasons and history are kept.</p>
                <button className="button button-primary admin-drawer-cta" disabled={busy} onClick={() => void clinicLifecycle(clinicDrawer, "reactivate")}>Reactivate clinic</button>
              </section>}
        </div>}
      </Drawer>
    </>}
  </main>;
}
