"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";
import { api, errorMessage, label, post, writeHeaders } from "../_lib/client";
import Drawer from "../_lib/drawer";
import { useToast } from "../_lib/toast";

type Stats = { total: number; pending: number; approved: number; rejected: number; recent_7d: number };
type Row = {
  id: string; clinic_name: string; owner_name: string; email: string; contact_number: string | null;
  clinic_type: string | null; requested_plan_code: string | null; status: string; submitted_at: string;
  reviewed_at: string | null; created_clinic_id: string | null; invitation_delivery: string; version: number;
};
type Detail = Row & { timezone: string; default_currency: string; reviewed_by_user_id: string | null; rejection_reason: string | null; invitation_id: string | null; created_at: string; updated_at: string };
type History = { id: string; action: string; outcome: string; created_at: string };
type Plan = { code: string; name: string; active: boolean };
type ActionResult = { setup_url: string; invitation_delivery: string } | null;

const STATUSES = ["pending", "approved", "rejected", "all"] as const;

function when(value: string | null): string {
  if (!value) return "—";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString();
}

const DELIVERY_NOTE: Record<string, string> = {
  manual: "No email provider is configured — copy the link above and send it to the owner yourself.",
  sent: "Accepted by the mail server (not a guarantee of inbox delivery).",
  failed: "Email delivery failed — copy the link above and send it to the owner yourself.",
  pending: "Delivery pending.",
};
const DELIVERY_LABEL: Record<string, string> = {
  manual: "Not sent — no mail provider",
  sent: "Accepted by mail server",
  failed: "Failed",
  pending: "Pending",
};

export default function SignupRequests() {
  const [rows, setRows] = useState<Row[]>([]);
  const [stats, setStats] = useState<Stats | null>(null);
  const [plans, setPlans] = useState<Plan[]>([]);
  const [statusFilter, setStatusFilter] = useState<string>("pending");
  const [search, setSearch] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const [open, setOpen] = useState<Row | null>(null);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [history, setHistory] = useState<History[]>([]);
  const [planCode, setPlanCode] = useState("");
  const [rejectReason, setRejectReason] = useState("");
  const [result, setResult] = useState<ActionResult>(null);

  const toast = useToast();

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const params = new URLSearchParams({ status: statusFilter, limit: "50" });
      if (search.trim()) params.set("search", search.trim());
      const [listRes, planRes] = await Promise.all([
        fetch(`/api/v1/admin/signup-requests?${params.toString()}`, { credentials: "include", cache: "no-store" }).then((r) => r.json()),
        api<Plan[]>("/api/v1/admin/plans?limit=50").catch(() => [] as Plan[]),
      ]);
      if (listRes?.error) throw new Error(listRes.error.message ?? "Could not load signup requests.");
      setRows(Array.isArray(listRes?.data) ? listRes.data : []);
      setStats(listRes?.meta?.stats ?? null);
      setPlans(Array.isArray(planRes) ? planRes.filter((p) => p.active) : []);
    } catch (reason) {
      setError(errorMessage(reason, "The signup requests could not be loaded."));
    } finally {
      setLoading(false);
    }
  }, [statusFilter, search]);
  useEffect(() => { void load(); }, [load]);

  const refresh = useCallback(async (id: string) => {
    try {
      const [d, h] = await Promise.all([
        api<Detail>(`/api/v1/admin/signup-requests/${id}`),
        api<History[]>(`/api/v1/admin/signup-requests/${id}/history`).catch(() => [] as History[]),
      ]);
      setDetail(d);
      setHistory(Array.isArray(h) ? h : []);
    } catch (reason) {
      toast.error(errorMessage(reason, "The request could not be loaded."));
    }
  }, [toast]);

  const openDetail = useCallback(async (row: Row) => {
    setOpen(row);
    setDetail(null); setHistory([]); setResult(null); setPlanCode(row.requested_plan_code ?? ""); setRejectReason("");
    await refresh(row.id);
  }, [refresh]);

  async function approve() {
    if (!detail) return;
    setBusy(true);
    try {
      const res = await post<{ setup_url: string; invitation_delivery: string; created_clinic_id: string }>(
        `/api/v1/admin/signup-requests/${detail.id}/approve`,
        { expected_version: detail.version, plan_code: planCode || null },
      );
      setResult({ setup_url: res.setup_url, invitation_delivery: res.invitation_delivery });
      toast.success("Clinic created and owner invitation issued.");
      await load();
      await refresh(detail.id);
    } catch (reason) {
      toast.error(errorMessage(reason, "The request could not be approved."));
    } finally {
      setBusy(false);
    }
  }

  async function reject(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!detail) return;
    setBusy(true);
    try {
      await post(`/api/v1/admin/signup-requests/${detail.id}/reject`, { expected_version: detail.version, reason: rejectReason.trim() });
      toast.success("Request rejected.");
      setOpen(null);
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The request could not be rejected."));
    } finally {
      setBusy(false);
    }
  }

  async function resend() {
    if (!detail) return;
    setBusy(true);
    try {
      const res = await api<{ setup_url: string; invitation_delivery: string }>(
        `/api/v1/admin/signup-requests/${detail.id}/resend-invitation`,
        { method: "POST", headers: writeHeaders() },
      );
      setResult({ setup_url: res.setup_url, invitation_delivery: res.invitation_delivery });
      toast.success("Owner invitation re-issued.");
      await refresh(detail.id);
    } catch (reason) {
      toast.error(errorMessage(reason, "The invitation could not be re-sent."));
    } finally {
      setBusy(false);
    }
  }

  async function copyLink(url: string) {
    try { await navigator.clipboard.writeText(url); toast.success("Setup link copied."); } catch { toast.error("Copy failed — select the link manually."); }
  }

  const badge = (s: string) => s === "approved" ? "status-paid" : s === "rejected" ? "status-void" : s === "expired" ? "status-contacted" : "status-pending";

  return <section className="inv-panel" id="signups" aria-label="Signup requests">
    <div className="surface-card-heading">
      <div><p className="eyebrow">CLIENT ONBOARDING</p><h2>Signup requests</h2></div>
      <button className="button button-secondary" type="button" onClick={() => void load()} disabled={loading}>Refresh <span>↻</span></button>
    </div>

    {stats && <div className="inv-stats admin-stat-grid">
      <div className="inv-stat is-dark"><p className="eyebrow">TOTAL</p><strong>{stats.total}</strong><small>+{stats.recent_7d} in 7d</small></div>
      <div className="inv-stat"><p className="eyebrow">PENDING</p><strong>{stats.pending}</strong><small>awaiting review</small></div>
      <div className="inv-stat"><p className="eyebrow">APPROVED</p><strong>{stats.approved}</strong><small>clinics created</small></div>
      <div className="inv-stat"><p className="eyebrow">REJECTED</p><strong>{stats.rejected}</strong><small>declined</small></div>
    </div>}

    <div className="inv-toolbar" style={{ display: "flex", gap: 12, flexWrap: "wrap", alignItems: "center", margin: "14px 0" }}>
      <div className="inv-tabs" role="tablist">
        {STATUSES.map((s) => <button key={s} role="tab" aria-selected={statusFilter === s} onClick={() => setStatusFilter(s)}>{label(s)}</button>)}
      </div>
      <input type="search" className="admin-search-input" placeholder="Search clinic, owner or email…" value={search} onChange={(e) => setSearch(e.target.value)} style={{ marginLeft: "auto", minWidth: 220 }} />
    </div>

    {error && <div className="workspace-alert" role="alert"><strong>{error}</strong><button className="ghost-button" onClick={() => void load()}>Try again <span>→</span></button></div>}
    {loading && <div className="inv-empty" role="status"><strong>Loading requests</strong><span>Fetching the onboarding queue…</span></div>}

    {!loading && rows.length === 0 && <div className="inv-empty"><strong>No {statusFilter === "all" ? "" : statusFilter} requests</strong><span>New clinic signups appear here for review.</span></div>}

    {!loading && rows.length > 0 && <div className="inv-list">
      {rows.map((row) => <article className="inv-row" key={row.id} style={{ cursor: "pointer" }} onClick={() => void openDetail(row)}>
        <div className="inv-mark">{row.clinic_name.slice(0, 2).toUpperCase()}</div>
        <div className="inv-main">
          <div className="inv-title"><h3>{row.clinic_name}</h3></div>
          <div className="inv-tags">
            <span className="inv-tag">{row.owner_name}</span>
            <span className="inv-tag">{row.email}</span>
            {row.clinic_type && <span className="inv-tag">{row.clinic_type}</span>}
            {row.requested_plan_code && <span className="inv-tag">plan: {row.requested_plan_code}</span>}
          </div>
          <small className="inv-sub">Submitted {when(row.submitted_at)}{row.created_clinic_id ? " · clinic created" : ""}</small>
        </div>
        <div className="inv-row-end"><div className="inv-actions">
          <span className={`pipeline-status ${badge(row.status)}`}>{row.status.toUpperCase()}</span>
        </div></div>
      </article>)}
    </div>}

    <Drawer open={!!open} onClose={() => setOpen(null)} title={open?.clinic_name ?? ""} subtitle="SIGNUP REQUEST">
      {!detail ? <p className="muted-mono">Loading…</p> : <div className="admin-drawer-body">
        <div className="form-grid">
          <label>Owner<input readOnly value={detail.owner_name} /></label>
          <label>Email<input readOnly value={detail.email} /></label>
          <label>Contact<input readOnly value={detail.contact_number ?? "—"} /></label>
          <label>Clinic type<input readOnly value={detail.clinic_type ?? "—"} /></label>
          <label>Requested plan<input readOnly value={detail.requested_plan_code ?? "—"} /></label>
          <label>Timezone<input readOnly value={detail.timezone} /></label>
          <label>Status<span className={`pipeline-status admin-drawer-status ${badge(detail.status)}`}>{detail.status.toUpperCase()}</span></label>
          <label>Submitted<input readOnly value={when(detail.submitted_at)} /></label>
          {detail.reviewed_at && <label>Reviewed<input readOnly value={when(detail.reviewed_at)} /></label>}
          {detail.created_clinic_id && <label>Created clinic<input readOnly value={detail.created_clinic_id} /></label>}
          {detail.rejection_reason && <label className="field-wide">Rejection reason<textarea readOnly rows={2} value={detail.rejection_reason} /></label>}
        </div>

        {result && <div className="workspace-alert" role="status" style={{ flexDirection: "column", alignItems: "stretch", gap: 8 }}>
          <strong>Owner setup link (shown once)</strong>
          <code style={{ wordBreak: "break-all", fontSize: 12 }}>{result.setup_url}</code>
          <div className="inv-actions"><button className="button button-secondary" type="button" onClick={() => void copyLink(result.setup_url)}>Copy link</button></div>
          <small className="muted-mono">{DELIVERY_NOTE[result.invitation_delivery] ?? ""}</small>
        </div>}

        {detail.status === "pending" && <>
          <h3 className="eyebrow packages-sub">APPROVE · CREATE CLINIC</h3>
          <div className="form-grid">
            <label>Assign plan <span className="drawer-note">optional</span>
              <select value={planCode} onChange={(e) => setPlanCode(e.target.value)}>
                <option value="">No plan (assign later)</option>
                {plans.map((p) => <option key={p.code} value={p.code}>{p.name} ({p.code})</option>)}
              </select>
            </label>
          </div>
          <p className="drawer-note">Approving creates one isolated clinic and issues a secure owner invitation. The owner sets their own password.</p>
          <button className="button button-primary" type="button" disabled={busy} onClick={() => void approve()}>{busy ? "Working…" : "Approve & create clinic"} <span>→</span></button>

          <h3 className="eyebrow packages-sub">REJECT</h3>
          <form className="drawer-form" onSubmit={reject}>
            <label>Reason<textarea required maxLength={1000} rows={2} value={rejectReason} onChange={(e) => setRejectReason(e.target.value)} placeholder="Why is this request declined?" /></label>
            <button className="button button-danger" type="submit" disabled={busy || !rejectReason.trim()}>Reject request</button>
          </form>
        </>}

        {detail.status === "approved" && <>
          <h3 className="eyebrow packages-sub">OWNER INVITATION</h3>
          <p className="drawer-note">Delivery: <strong>{DELIVERY_LABEL[detail.invitation_delivery] ?? label(detail.invitation_delivery)}</strong>. If the first link expired or was lost, re-issue a fresh one (the old link stops working).</p>
          <button className="button button-secondary" type="button" disabled={busy} onClick={() => void resend()}>{busy ? "Working…" : "Re-send owner invitation"}</button>
        </>}

        <h3 className="eyebrow packages-sub">REVIEW HISTORY</h3>
        <div className="inv-list">
          {history.length === 0 ? <div className="inv-empty"><strong>No recorded actions yet</strong><span>Approve/reject events appear here.</span></div>
            : history.map((h) => <article className="inv-row" key={h.id}>
                <div className="inv-mark">⊙</div>
                <div className="inv-main"><div className="inv-title"><h3>{h.action}</h3></div><small className="inv-sub">{when(h.created_at)}</small></div>
                <div className="inv-row-end"><div className="inv-actions"><span className={`pipeline-status ${h.outcome === "success" ? "status-paid" : "status-void"}`}>{h.outcome.toUpperCase()}</span></div></div>
              </article>)}
        </div>
      </div>}
    </Drawer>
  </section>;
}
