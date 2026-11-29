"use client";

import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import { api, del, errorMessage, label, patch, post, writeHeaders } from "../_lib/client";
import { useToast } from "../_lib/toast";
import { useConfirm } from "../_lib/confirm";
import Drawer from "../_lib/drawer";
import PlatformOverview from "./platform-overview";
import SignupRequests from "./signup-requests";

type Clinic = { id: string; name: string; slug: string; status: string; timezone: string; locale: string; version: number; created_at: string; updated_at: string; archived_at: string | null; subscription_status: string | null; renewal_at: string | null; subscription_ends_at: string | null; plan_name: string | null; plan_code: string | null };
type Metrics = { http: Record<string, unknown>; database_pool: { size: number; checked_out: number; overflow: number }; background_jobs: { queued: number; running: number; failed: number; oldest_queued_at: string | null }; telemetry: { appointments: Record<string, number>; booking: Record<string, number | null>; scan_backlog: number; storage_failures: number; publish_failures: number }; billing: Record<string, number> };
type AuditRow = { id: string; action: string; entity_type: string; outcome: string; request_id: string; created_at: string };
type SupportRow = { id: string; clinic_id: string; requested_by_user_id: string; approved_by_user_id: string; reason: string; permissions: Record<string, boolean>; starts_at: string; expires_at: string; revoked_at: string | null };
type Plan = { id: string; code: string; name: string; active: boolean; created_at: string; limits: Record<string, { limit_value: number | null; enabled: boolean }> };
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

// Copy for every clinic lifecycle command. Archive is the console's "delete": the
// tenant leaves the list but its records stay, so it can always be restored.
type ClinicAction = "suspend" | "reactivate" | "archive" | "restore";
const LIFECYCLE: Record<ClinicAction, { title: string; message: string; done: string; danger: boolean }> = {
  suspend: { title: "Suspend clinic", message: "All active sessions will be revoked and booking tokens invalidated. The tenant keeps its data and can be reactivated later.", done: "Clinic suspended.", danger: true },
  reactivate: { title: "Reactivate clinic", message: "The clinic will be reactivated and users can sign in again.", done: "Clinic reactivated.", danger: false },
  archive: { title: "Archive clinic", message: "The clinic leaves the tenant list and every session and booking token is revoked. Its records are kept — restore it from the Archived view at any time.", done: "Clinic archived.", danger: true },
  restore: { title: "Restore clinic", message: "The clinic returns to the tenant list and users can sign in again.", done: "Clinic restored.", danger: false },
};

export default function AdminPage() {
  const [tab, setTab] = useState<Tab>("clinics");
  const [clinics, setClinics] = useState<Clinic[]>([]);
  const [archivedClinics, setArchivedClinics] = useState<Clinic[]>([]);
  const [clinicView, setClinicView] = useState<"active" | "archived">("active");
  const [clinicEdit, setClinicEdit] = useState<{ name: string; timezone: string; locale: string } | null>(null);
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
  const [annEditingId, setAnnEditingId] = useState<string | null>(null);
  const [auditFilter, setAuditFilter] = useState("");

  const [annTitle, setAnnTitle] = useState("");
  const [annBody, setAnnBody] = useState("");
  const [annSeverity, setAnnSeverity] = useState("info");

  const [planForm, setPlanForm] = useState(false);
  const [planCode, setPlanCode] = useState("");
  const [planName, setPlanName] = useState("");
  const [planEditId, setPlanEditId] = useState<string | null>(null);
  const [planDraft, setPlanDraft] = useState<{ name: string; active: boolean }>({ name: "", active: true });
  const [limitDrafts, setLimitDrafts] = useState<Record<string, { value: string; enabled: boolean }>>({});
  const [newLimit, setNewLimit] = useState<{ code: string; value: string }>({ code: "", value: "" });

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
      const [clinicData, archivedData, metricsData, supportData, auditData, planData, announcementData] = await Promise.all([
        api<Clinic[]>("/api/v1/admin/clinics?limit=50").catch(() => [] as Clinic[]),
        api<Clinic[]>("/api/v1/admin/clinics?limit=50&archived=true").catch(() => [] as Clinic[]),
        api<Metrics>("/api/v1/admin/metrics").catch(() => null),
        api<SupportRow[]>("/api/v1/admin/support-access").catch(() => [] as SupportRow[]),
        api<AuditRow[]>("/api/v1/admin/audit?limit=50").catch(() => [] as AuditRow[]),
        api<Plan[]>("/api/v1/admin/plans?limit=50").catch(() => [] as Plan[]),
        api<Announcement[]>("/api/v1/admin/announcements?limit=50").catch(() => [] as Announcement[]),
      ]);
      setClinics(Array.isArray(clinicData) ? clinicData : []);
      setArchivedClinics(Array.isArray(archivedData) ? archivedData : []);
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

  function openClinic(clinic: Clinic) {
    setClinicDrawer(clinic);
    setClinicEdit({ name: clinic.name, timezone: clinic.timezone, locale: clinic.locale });
  }

  async function clinicLifecycle(clinic: Clinic, action: ClinicAction) {
    const copy = LIFECYCLE[action];
    const ok = await confirm({ title: `${copy.title} — ${clinic.name}`, message: copy.message, confirmLabel: label(action), danger: copy.danger });
    if (!ok) return;
    setBusy(true);
    try {
      await post(`/api/v1/admin/clinics/${clinic.id}/lifecycle`, { action, expected_version: clinic.version, reason: `Platform admin ${action}` });
      toast.success(copy.done);
      setClinicDrawer(null);
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, `The clinic could not be ${action}ed.`));
    } finally {
      setBusy(false);
    }
  }

  async function saveClinic(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!clinicDrawer || !clinicEdit) return;
    setBusy(true);
    try {
      const updated = await patch<Clinic>(`/api/v1/admin/clinics/${clinicDrawer.id}`, { ...clinicEdit, expected_version: clinicDrawer.version });
      toast.success("Clinic details saved.");
      setClinicDrawer({ ...clinicDrawer, name: updated.name, timezone: updated.timezone, locale: updated.locale, version: updated.version });
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The clinic details could not be saved."));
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

  function openAnnouncement(item: Announcement | null) {
    setAnnTitle(item?.title ?? "");
    setAnnBody(item?.body ?? "");
    setAnnSeverity(item?.severity ?? "info");
    setAnnEditingId(item?.id ?? null);
    setAnnouncementForm(true);
  }

  async function saveAnnouncement(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    const body = { title: annTitle.trim(), body: annBody.trim(), severity: annSeverity };
    try {
      if (annEditingId) {
        await patch(`/api/v1/admin/announcements/${annEditingId}`, body);
        toast.success("Announcement updated.");
      } else {
        await post("/api/v1/admin/announcements", body);
        toast.success("Announcement published.");
      }
      setAnnTitle("");
      setAnnBody("");
      setAnnEditingId(null);
      setAnnouncementForm(false);
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The announcement could not be saved."));
    } finally {
      setBusy(false);
    }
  }

  async function deleteAnnouncement(item: Announcement) {
    const ok = await confirm({ title: `Delete “${item.title}”`, message: "The notice disappears from every clinic's announcement feed. This cannot be undone.", confirmLabel: "Delete", danger: true });
    if (!ok) return;
    setBusy(true);
    try {
      await del(`/api/v1/admin/announcements/${item.id}`);
      toast.success("Announcement deleted.");
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The announcement could not be deleted."));
    } finally {
      setBusy(false);
    }
  }

  function openPlan(plan: Plan) {
    setPlanEditId(plan.id);
    setPlanDraft({ name: plan.name, active: plan.active });
    setLimitDrafts(Object.fromEntries(Object.entries(plan.limits).map(([code, limit]) => [code, { value: limit.limit_value === null ? "" : String(limit.limit_value), enabled: limit.enabled }])));
    setNewLimit({ code: "", value: "" });
  }

  async function createPlan(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    try {
      await post("/api/v1/admin/plans", { code: planCode.trim(), name: planName.trim(), limits: {} });
      toast.success("Plan created.");
      setPlanCode("");
      setPlanName("");
      setPlanForm(false);
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The plan could not be created."));
    } finally {
      setBusy(false);
    }
  }

  async function savePlan() {
    if (!planEdit) return;
    setBusy(true);
    try {
      await patch(`/api/v1/admin/plans/${planEdit.id}`, { name: planDraft.name.trim(), active: planDraft.active });
      toast.success("Plan updated.");
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The plan could not be updated."));
    } finally {
      setBusy(false);
    }
  }

  async function saveLimit(plan: Plan, code: string) {
    const draft = limitDrafts[code] ?? { value: plan.limits[code]?.limit_value === null || plan.limits[code] === undefined ? "" : String(plan.limits[code].limit_value), enabled: plan.limits[code]?.enabled ?? true };
    setBusy(true);
    try {
      await api(`/api/v1/admin/plans/${plan.id}/limits/${encodeURIComponent(code)}`, { method: "PUT", headers: writeHeaders(), body: JSON.stringify({ limit_value: draft.value === "" ? null : Number(draft.value), enabled: draft.enabled }) });
      toast.success(`Limit “${code}” saved.`);
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The limit could not be saved."));
    } finally {
      setBusy(false);
    }
  }

  async function addLimit(plan: Plan) {
    const code = newLimit.code.trim();
    if (!code) return;
    setBusy(true);
    try {
      await api(`/api/v1/admin/plans/${plan.id}/limits/${encodeURIComponent(code)}`, { method: "PUT", headers: writeHeaders(), body: JSON.stringify({ limit_value: newLimit.value === "" ? null : Number(newLimit.value), enabled: true }) });
      toast.success(`Limit “${code}” added.`);
      setNewLimit({ code: "", value: "" });
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The limit could not be added."));
    } finally {
      setBusy(false);
    }
  }

  async function deletePlan(plan: Plan) {
    const ok = await confirm({ title: `Delete plan “${plan.name}”`, message: "A plan that any clinic subscription references cannot be deleted — deactivate it instead.", confirmLabel: "Delete", danger: true });
    if (!ok) return;
    setBusy(true);
    try {
      await del(`/api/v1/admin/plans/${plan.id}`);
      toast.success("Plan deleted.");
      setPlanEditId(null);
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The plan could not be deleted."));
    } finally {
      setBusy(false);
    }
  }

  const filteredClinics = useMemo(() => {
    if (!search) return clinics;
    const q = search.toLowerCase();
    return clinics.filter((c) => c.name.toLowerCase().includes(q) || c.slug.toLowerCase().includes(q));
  }, [clinics, search]);

  const filteredArchived = useMemo(() => {
    if (!search) return archivedClinics;
    const q = search.toLowerCase();
    return archivedClinics.filter((c) => c.name.toLowerCase().includes(q) || c.slug.toLowerCase().includes(q));
  }, [archivedClinics, search]);

  // Derived, not a snapshot: after any save reload() replaces `plans`, and the open
  // plan drawer has to show the limits that were just written.
  const planEdit = plans.find((p) => p.id === planEditId) ?? null;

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
          <span className="inv-count">{clinics.length} ACTIVE · {archivedClinics.length} ARCHIVED</span>
        </div>
        <div className="inv-toolbar admin-subtoolbar">
          <div className="inv-tabs admin-subtabs" role="tablist" aria-label="Clinic directory view">
            <button role="tab" aria-selected={clinicView === "active"} onClick={() => setClinicView("active")}>Active <b>{clinics.length}</b></button>
            <button role="tab" aria-selected={clinicView === "archived"} onClick={() => setClinicView("archived")}>Archived <b>{archivedClinics.length}</b></button>
          </div>
          <div className="inv-search"><input type="search" className="admin-search-input" placeholder="Search clinics…" value={search} onChange={(e) => setSearch(e.target.value)} /></div>
        </div>
        {(clinicView === "active" ? filteredClinics : filteredArchived).length === 0
          ? <div className="inv-empty"><strong>{search ? "No matching clinics" : clinicView === "archived" ? "No archived clinics" : "No clinics registered"}</strong><span>{clinicView === "archived" ? "Archiving a clinic moves it here — it can be restored at any time." : "Tenants appear here after onboarding."}</span></div>
          : <div className="inv-list">
            {(clinicView === "active" ? filteredClinics : filteredArchived).map((clinic) => <article className="inv-row is-clickable admin-clinic-row" key={clinic.id} onClick={() => openClinic(clinic)}>
              <div className="inv-mark">{clinic.name.slice(0, 2).toUpperCase()}</div>
              <div className="inv-main">
                <div className="inv-title"><h3>{clinic.name}</h3></div>
                <div className="inv-tags">
                  <span className="inv-tag">{clinic.slug}</span>
                  <span className="inv-tag">{clinic.timezone}</span>
                  {clinic.plan_name && <span className="inv-tag">{clinic.plan_name}</span>}
                </div>
                <small className="inv-sub">Created {shortDate(clinic.created_at)}{
                  clinic.archived_at ? ` · Archived ${shortDate(clinic.archived_at)}`
                  : clinic.subscription_status ? ` · Subscription: ${label(clinic.subscription_status)}`
                  : " · No subscription"}</small>
              </div>
              <div className="inv-row-end">
                <div className="inv-actions">
                  <span className={`pipeline-status ${clinic.archived_at || clinic.status !== "active" ? "status-void" : "status-paid"}`}>{clinic.archived_at ? "ARCHIVED" : clinic.status.toUpperCase()}</span>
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
          <div className="inv-toolbar-end">
            <span className="inv-count">{plans.length} PLANS</span>
            <button className="button button-primary" onClick={() => { setPlanForm((v) => !v); setPlanCode(""); setPlanName(""); }}>{planForm ? "Cancel" : "New plan"} <span>{planForm ? "✕" : "＋"}</span></button>
          </div>
        </div>

        {planForm && <form className="inv-form" onSubmit={(e) => void createPlan(e)}>
          <div className="inv-form-head">
            <div><p className="eyebrow">NEW PLAN</p><h3>Add a subscription tier.</h3><p>Feature limits are added from the plan&apos;s edit drawer.</p></div>
          </div>
          <div className="inv-form-body">
            <div className="admin-field-grid">
              <label className="admin-field"><span>Name</span><input required maxLength={160} value={planName} onChange={(e) => setPlanName(e.target.value)} placeholder="Clinic Plus" /></label>
              <label className="admin-field"><span>Code<i>lowercase, permanent</i></span><input required maxLength={80} pattern="[a-z0-9][a-z0-9_-]*" value={planCode} onChange={(e) => setPlanCode(e.target.value)} placeholder="clinic_plus" /></label>
            </div>
          </div>
          <div className="inv-form-foot">
            <button className="button button-primary" type="submit" disabled={busy}>{busy ? "Creating…" : "Create plan"} <span>↗</span></button>
          </div>
        </form>}

        {plans.length === 0 && !planForm ? <div className="inv-empty"><strong>No plans configured</strong><span>Create plans to offer subscription tiers.</span></div>
          : <div className="inv-list">
            {plans.map((plan) => <article className="inv-row" key={plan.id}>
              <div className="inv-mark">{plan.code.slice(0, 2).toUpperCase()}</div>
              <div className="inv-main">
                <div className="inv-title"><h3>{plan.name}</h3></div>
                <small className="inv-sub">Code: {plan.code} · {Object.keys(plan.limits).length} feature limits</small>
                <small className="inv-sub">Created {shortDate(plan.created_at)}</small>
                {Object.keys(plan.limits).length > 0 && <div className="inv-tags admin-plan-tags">
                  {Object.entries(plan.limits).map(([code, limit]) => <span key={code} className="inv-tag">{code}: {limit.limit_value ?? "unlimited"}{!limit.enabled ? " (off)" : ""}</span>)}
                </div>}
              </div>
              <div className="inv-row-end">
                <div className="inv-actions">
                  <span className={`pipeline-status ${plan.active ? "status-paid" : "status-void"}`}>{plan.active ? "ACTIVE" : "INACTIVE"}</span>
                  <button className="text-control" disabled={busy} onClick={() => openPlan(plan)}>Edit</button>
                  <button className="text-control danger-control" disabled={busy} onClick={() => void deletePlan(plan)}>Delete</button>
                </div>
              </div>
            </article>)}
          </div>}
      </section>}

      {/* === Announcements tab === */}
      {tab === "announcements" && <section className="inv-panel">
        <div className="surface-card-heading">
          <div><p className="eyebrow">SYSTEM ANNOUNCEMENTS</p><h2>Broadcast messages</h2></div>
          <button className="button button-primary" onClick={() => { if (announcementForm) { setAnnouncementForm(false); setAnnEditingId(null); } else { openAnnouncement(null); } }}>{announcementForm ? "Cancel" : "New"} <span>{announcementForm ? "✕" : "＋"}</span></button>
        </div>

        {announcementForm && <form className="inv-form" onSubmit={(e) => void saveAnnouncement(e)}>
          <div className="inv-form-head">
            <div><p className="eyebrow">{annEditingId ? "EDIT ANNOUNCEMENT" : "NEW ANNOUNCEMENT"}</p><h3>{annEditingId ? "Update the broadcast." : "Broadcast to every clinic."}</h3><p>Announcements appear in the platform notice feed.</p></div>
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
            <button className="button button-primary" type="submit" disabled={busy}>{busy ? "Saving…" : annEditingId ? "Save changes" : "Publish announcement"} <span>↗</span></button>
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
                  <button className="text-control" disabled={busy} onClick={() => openAnnouncement(item)}>Edit</button>
                  <button className="text-control danger-control" disabled={busy} onClick={() => void deleteAnnouncement(item)}>Delete</button>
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
          {!clinicDrawer.archived_at && clinicEdit && <form className="admin-drawer-panel" onSubmit={(e) => void saveClinic(e)}>
            <h3>Edit details <span>name · timezone · locale</span></h3>
            <div className="admin-field-grid">
              <label className="admin-field admin-field-wide"><span>Clinic name</span><input required maxLength={200} value={clinicEdit.name} onChange={(e) => setClinicEdit({ ...clinicEdit, name: e.target.value })} /></label>
              <label className="admin-field"><span>Timezone</span><input required maxLength={60} value={clinicEdit.timezone} onChange={(e) => setClinicEdit({ ...clinicEdit, timezone: e.target.value })} placeholder="Asia/Karachi" /></label>
              <label className="admin-field"><span>Locale</span><input required maxLength={20} value={clinicEdit.locale} onChange={(e) => setClinicEdit({ ...clinicEdit, locale: e.target.value })} placeholder="en" /></label>
            </div>
            <p className="admin-hint">The public address stays <strong>/{clinicDrawer.slug}</strong> — changing the slug would break every shared link.</p>
            <button className="button button-primary admin-drawer-cta" type="submit" disabled={busy || !clinicEdit.name.trim()}>{busy ? "Saving…" : "Save details"} <span>→</span></button>
          </form>}

          <dl className="admin-facts">
            <div><dt>Status</dt><dd><span className={`pipeline-status admin-drawer-status ${clinicDrawer.status === "active" && !clinicDrawer.archived_at ? "status-paid" : "status-void"}`}>{clinicDrawer.archived_at ? "ARCHIVED" : clinicDrawer.status.toUpperCase()}</span></dd></div>
            <div><dt>Plan</dt><dd>{clinicDrawer.plan_name ?? "No plan"}</dd></div>
            <div><dt>Subscription</dt><dd>{clinicDrawer.subscription_status ? label(clinicDrawer.subscription_status) : "None"}</dd></div>
            {clinicDrawer.renewal_at && <div><dt>Renewal</dt><dd>{date(clinicDrawer.renewal_at)}</dd></div>}
            <div><dt>Timezone</dt><dd>{clinicDrawer.timezone}</dd></div>
            <div><dt>Locale</dt><dd>{clinicDrawer.locale}</dd></div>
            <div><dt>Created</dt><dd>{date(clinicDrawer.created_at)}</dd></div>
            <div><dt>Updated</dt><dd>{date(clinicDrawer.updated_at)}</dd></div>
            <div><dt>Version</dt><dd className="admin-fact-mono">v{clinicDrawer.version}</dd></div>
            <div><dt>Clinic ID</dt><dd className="admin-fact-mono">{clinicDrawer.id}</dd></div>
            {clinicDrawer.archived_at && <div><dt>Archived</dt><dd>{date(clinicDrawer.archived_at)}</dd></div>}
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
          {clinicDrawer.archived_at
            ? <section className="admin-drawer-panel admin-drawer-panel-good">
                <h3>Restore clinic <span>undo archive</span></h3>
                <p className="admin-hint">The clinic returns to the tenant list and users can sign in again. Nothing was deleted while it was archived.</p>
                <button className="button button-primary admin-drawer-cta" disabled={busy} onClick={() => void clinicLifecycle(clinicDrawer, "restore")}>Restore clinic</button>
              </section>
            : <>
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
                <section className="admin-drawer-panel admin-drawer-panel-danger">
                  <h3>Delete clinic <span>archive, not erase</span></h3>
                  <p className="admin-hint">The clinic leaves the tenant list and all access is revoked. Its records are kept — restore it from the Archived view at any time.</p>
                  <button className="button button-danger admin-drawer-cta" disabled={busy} onClick={() => void clinicLifecycle(clinicDrawer, "archive")}>Archive clinic</button>
                </section>
              </>}
        </div>}
      </Drawer>

      {/* Plan detail drawer */}
      <Drawer open={!!planEdit} onClose={() => setPlanEditId(null)} title={planEdit?.name ?? ""} subtitle="SUBSCRIPTION PLAN" width={520}>
        {planEdit && <div className="admin-drawer-body">
          <section className="admin-drawer-panel">
            <h3>Plan details</h3>
            <div className="admin-field-grid">
              <label className="admin-field"><span>Name</span><input required maxLength={160} value={planDraft.name} onChange={(e) => setPlanDraft({ ...planDraft, name: e.target.value })} /></label>
              <label className="admin-field"><span>Status</span>
                <select value={planDraft.active ? "active" : "inactive"} onChange={(e) => setPlanDraft({ ...planDraft, active: e.target.value === "active" })}>
                  <option value="active">Active</option>
                  <option value="inactive">Inactive</option>
                </select>
              </label>
            </div>
            <p className="admin-hint">Inactive plans stay on existing subscriptions but cannot be chosen for new clinics. The code <strong>{planEdit.code}</strong> is permanent.</p>
            <button className="button button-primary admin-drawer-cta" type="button" disabled={busy || !planDraft.name.trim()} onClick={() => void savePlan()}>{busy ? "Saving…" : "Save details"} <span>→</span></button>
          </section>

          <section className="admin-drawer-panel">
            <h3>Feature limits <span>{Object.keys(planEdit.limits).length} set</span></h3>
            <div className="admin-limit-list">
              {Object.keys(planEdit.limits).length === 0 && <p className="admin-hint">No limits yet — add the first one below. A limit without a value means unlimited.</p>}
              {Object.entries(planEdit.limits).map(([code, limit]) => {
                const draft = limitDrafts[code] ?? { value: limit.limit_value === null ? "" : String(limit.limit_value), enabled: limit.enabled };
                return <div className="admin-limit-row" key={code}>
                  <span className="admin-limit-name">{code}</span>
                  <input type="number" min={0} aria-label={`Limit value for ${code}`} placeholder="unlimited" value={draft.value} onChange={(e) => setLimitDrafts({ ...limitDrafts, [code]: { ...draft, value: e.target.value } })} />
                  <label className="admin-limit-toggle"><input type="checkbox" checked={draft.enabled} onChange={(e) => setLimitDrafts({ ...limitDrafts, [code]: { ...draft, enabled: e.target.checked } })} />On</label>
                  <button className="text-control" type="button" disabled={busy} onClick={() => void saveLimit(planEdit, code)}>Save</button>
                </div>;
              })}
            </div>
            <div className="admin-limit-add">
              <input className="admin-limit-code" aria-label="New feature code" name="feature_code" data-no-capitalize placeholder="feature_code" maxLength={80} value={newLimit.code} onChange={(e) => setNewLimit({ ...newLimit, code: e.target.value })} />
              <input type="number" min={0} aria-label="New limit value" placeholder="unlimited" value={newLimit.value} onChange={(e) => setNewLimit({ ...newLimit, value: e.target.value })} />
              <button className="button button-secondary" type="button" disabled={busy || !newLimit.code.trim()} onClick={() => void addLimit(planEdit)}>Add limit</button>
            </div>
          </section>

          <section className="admin-drawer-panel admin-drawer-panel-danger">
            <h3>Delete plan <span>permanent</span></h3>
            <p className="admin-hint">A plan that any clinic subscription references cannot be deleted — deactivate it instead so billing history keeps its plan.</p>
            <button className="button button-danger admin-drawer-cta" type="button" disabled={busy} onClick={() => void deletePlan(planEdit)}>Delete plan</button>
          </section>
        </div>}
      </Drawer>
    </>}
  </main>;
}
