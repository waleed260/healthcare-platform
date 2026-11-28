"use client";

import Link from "next/link";
import { KeyboardEvent, ReactNode, useCallback, useEffect, useMemo, useState } from "react";
import { api, errorMessage } from "../_lib/client";
import { useToast } from "../_lib/toast";
import { useClinicCurrency } from "../_lib/clinic-context";
import ReportBuilder from "./report-builder";

type Pair = { current: number; prior: number };
type Kpis = { appointments: Pair; appointments_completed: Pair; no_shows: Pair; new_patients: Pair; leads: Pair; conversions: Pair; paid_minor?: Pair; invoiced_minor?: Pair; patients_billed?: Pair };
type Financial = { invoices: number; invoiced_minor: number; outstanding_minor: number; outstanding_all_minor: number; paid_minor: number; collected_minor: number; refunds_minor: number; net_collected_minor: number; payment_methods: { method: string; payments: number; paid_minor: number }[]; aging: { bucket: string; invoices: number; outstanding_minor: number }[] };
type QueueStats = { arrivals: number; completed: number; cancelled: number; waiting_now: number; in_service_now: number; backlog: number; avg_wait_seconds: number; wait_samples: number };
type FollowUpHealth = { overdue: number; due_today: number; upcoming: number; completed: number };
type InventoryHealth = { tracked: number; in_stock: number; low_stock: number; out_of_stock: number };
type Report = { period_days: number; appointments: { status: string; count: number }[]; patients_created: number; leads: { status: string; count: number }[]; kpis: Kpis; financial: Financial | null; queue: QueueStats; package_utilization: { packages: number; sessions_purchased: number; sessions_used: number; sessions_remaining: number }; operational: { waiting_patients: number; followups_due: number; no_shows: number; low_inventory: number; followups: FollowUpHealth; inventory: InventoryHealth } };
type Branch = { id: string; name: string };
type Session = { permissions?: string[] };
type DailyStat = { date: string; appointments: number; new_patients: number; revenue_minor: number; no_shows: number };
type ChannelStat = { channel: string; leads: number; converted: number };
type FunnelStep = { stage: string; count: number };
type TopService = { name: string; count: number; revenue_minor: number };
type Section = "trends" | "care" | "demand" | "cash" | "ops" | "builder";
type ChartMetric = "appointments" | "new_patients" | "revenue_minor" | "no_shows";

const SECTIONS: { key: Section; label: string }[] = [
  { key: "trends", label: "Trends" },
  { key: "care", label: "Care Flow" },
  { key: "demand", label: "Demand" },
  { key: "cash", label: "Cash Position" },
  { key: "ops", label: "Operational Health" },
  { key: "builder", label: "Report Builder" },
];
const METRICS: { key: ChartMetric; label: string }[] = [
  { key: "appointments", label: "Appointments" },
  { key: "new_patients", label: "New patients" },
  { key: "revenue_minor", label: "Revenue" },
  { key: "no_shows", label: "No-shows" },
];
const AGING_LABELS: Record<string, string> = { "0_29": "0–29 days", "30_59": "30–59 days", "60_89": "60–89 days", "90_plus": "90+ days" };

const label = (value: string) => value.replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
const agingLabel = (bucket: string) => AGING_LABELS[bucket] ?? label(bucket);
const shortDate = (iso: string) => new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" }).format(new Date(iso));
const channelColors = ["#274c42", "#3d7a6a", "#5ba894", "#8cc5b3", "#b84f38", "#d4795e"];
// The chart endpoints take 7d/30d/90d/365d; map the report window onto that.
const rangeForDays = (value: string) => (value === "7" ? "7d" : value === "90" ? "90d" : value === "365" ? "365d" : "30d");
const money = (minor: number, currency: string) => new Intl.NumberFormat(undefined, { style: "currency", currency, maximumFractionDigits: 0 }).format(minor / 100);
const compactMoney = (minor: number, currency: string) => new Intl.NumberFormat(undefined, { style: "currency", currency, notation: "compact", maximumFractionDigits: 1 }).format(minor / 100);
const rate = (num: number, den: number) => (den > 0 ? num / den : 0);
const duration = (s: number) => (s >= 3600 ? `${Math.round(s / 3600)}h ${Math.round((s % 3600) / 60)}m` : s >= 60 ? `${Math.round(s / 60)}m` : `${Math.round(s)}s`);
const pctFmt = (value: number) => `${Math.round(value * 100)}%`;
// Count/amount KPIs compare as a % change; rate KPIs compare in percentage points.
const delta = (current: number, prior: number): { label: string; up: boolean } => {
  if (prior === 0) return { label: current > 0 ? "new" : "—", up: current >= 0 };
  const change = Math.round(((current - prior) / prior) * 100);
  return { label: `${change >= 0 ? "+" : ""}${change}% vs prior`, up: change >= 0 };
};
const pointDelta = (current: number, prior: number): { label: string; up: boolean } => {
  const points = Math.round((current - prior) * 100);
  return { label: `${points >= 0 ? "+" : ""}${points} pts vs prior`, up: points >= 0 };
};
// Reuse the Analytics card trend colours; for "lower is better" KPIs an increase is a down-trend.
const trendCls = (up: boolean, goodWhenUp = true) => (up === goodWhenUp ? "trend-up" : "trend-down");

// Small presentational helpers keep each tab panel readable.
function Stat({ label: statLabel, value, hint, tone }: { label: string; value: string | number; hint?: string; tone?: "dark" | "warn" | "good" }) {
  return <div className={`rep-stat${tone ? ` is-${tone}` : ""}`}>
    <span>{statLabel}</span>
    <strong>{value}</strong>
    {hint && <small>{hint}</small>}
  </div>;
}

function BarRow({ label: rowLabel, value, max, meta, tone }: { label: string; value: number; max: number; meta: string; tone?: "warn" | "soft" | "muted" }) {
  return <div className="rep-bar-row">
    <span>{rowLabel}</span>
    <div className="rep-track"><span className={`rep-fill${tone ? ` is-${tone}` : ""}`} style={{ width: `${Math.max(value > 0 ? 3 : 0, (value / Math.max(1, max)) * 100)}%` }} /></div>
    <span className="rep-value">{meta}</span>
  </div>;
}

function Panel({ eyebrow, title, note, aside, children }: { eyebrow: string; title: string; note?: string; aside?: ReactNode; children: ReactNode }) {
  return <section className="rep-panel">
    <div className="rep-panel-head">
      <div>
        <p className="eyebrow">{eyebrow}</p>
        <h2>{title}</h2>
        {note && <p>{note}</p>}
      </div>
      {aside}
    </div>
    {children}
  </section>;
}

export default function ReportsPage() {
  const clinicCurrency = useClinicCurrency();
  const [report, setReport] = useState<Report | null>(null);
  const [days, setDays] = useState("30");
  const [branchId, setBranchId] = useState("");
  const [branches, setBranches] = useState<Branch[]>([]);
  const [permissions, setPermissions] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [section, setSection] = useState<Section>("trends");
  const [metric, setMetric] = useState<ChartMetric>("appointments");
  const [daily, setDaily] = useState<DailyStat[]>([]);
  const [channels, setChannels] = useState<ChannelStat[]>([]);
  const [funnel, setFunnel] = useState<FunnelStep[]>([]);
  const [topServices, setTopServices] = useState<TopService[]>([]);
  const toast = useToast();

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const params = new URLSearchParams({ days });
      if (branchId) params.set("branch_id", branchId);
      const [reportData, sessionData, branchData] = await Promise.all([
        api<Report>(`/api/v1/operations/reporting-summary?${params}`),
        api<Session>("/api/v1/auth/me"),
        api<Branch[]>("/api/v1/branches?limit=100").catch(() => []),
      ]);
      setReport(reportData);
      setPermissions(sessionData.permissions ?? []);
      setBranches(branchData ?? []);
      // Trend charts are clinic-wide (the chart endpoints take no branch) and must not fail the
      // summary, so they load separately and tolerate partial failure.
      const range = rangeForDays(days);
      const charts = await Promise.allSettled([
        api<DailyStat[]>(`/api/v1/operations/analytics/daily?range=${range}`),
        api<ChannelStat[]>(`/api/v1/operations/analytics/channels?range=${range}`),
        api<FunnelStep[]>(`/api/v1/operations/analytics/funnel?range=${range}`),
        api<TopService[]>(`/api/v1/operations/analytics/top-services?range=${range}`),
      ]);
      const val = <T,>(r: PromiseSettledResult<T | null>, fb: T): T => (r.status === "fulfilled" ? (r.value ?? fb) : fb);
      setDaily(val(charts[0], [])); setChannels(val(charts[1], [])); setFunnel(val(charts[2], [])); setTopServices(val(charts[3], []));
    } catch (reason) {
      setError(errorMessage(reason, "The report could not be loaded."));
    } finally {
      setLoading(false);
    }
  }, [days, branchId]);
  useEffect(() => { void load(); }, [load]);

  // The backend export queue only knows patient-access and audit exports, so the
  // summary is written to CSV from the data already on screen.
  function exportReport() {
    if (!report) return;
    const rows: string[][] = [["section", "key", "count", "amount_minor"]];
    report.appointments.forEach((a) => rows.push(["appointments", a.status, String(a.count), ""]));
    rows.push(["patients", "created", String(report.patients_created), ""]);
    report.leads.forEach((l) => rows.push(["leads", l.status, String(l.count), ""]));
    Object.entries(report.kpis).forEach(([key, pair]) => pair && rows.push(["kpi", key, String(pair.current), String(pair.prior)]));
    if (report.financial) {
      rows.push(["financial", "invoices", String(report.financial.invoices), String(report.financial.invoiced_minor)]);
      rows.push(["financial", "collected", "", String(report.financial.collected_minor)]);
      rows.push(["financial", "refunds", "", String(report.financial.refunds_minor)]);
      rows.push(["financial", "net_collected", "", String(report.financial.net_collected_minor)]);
      rows.push(["financial", "outstanding_window", "", String(report.financial.outstanding_minor)]);
      rows.push(["financial", "outstanding_all_open", "", String(report.financial.outstanding_all_minor)]);
      report.financial.payment_methods.forEach((m) => rows.push(["payment_method", m.method, String(m.payments), String(m.paid_minor)]));
      report.financial.aging.forEach((b) => rows.push(["aging", b.bucket, String(b.invoices), String(b.outstanding_minor)]));
    }
    Object.entries(report.queue).forEach(([k, v]) => rows.push(["queue", k, String(v), ""]));
    Object.entries(report.package_utilization).forEach(([k, v]) => rows.push(["packages", k, String(v), ""]));
    (["waiting_patients", "followups_due", "no_shows", "low_inventory"] as const).forEach((k) => rows.push(["operational", k, String(report.operational[k]), ""]));
    Object.entries(report.operational.followups).forEach(([k, v]) => rows.push(["followups", k, String(v), ""]));
    Object.entries(report.operational.inventory).forEach(([k, v]) => rows.push(["inventory", k, String(v), ""]));
    const csv = rows.map((r) => r.map((c) => `"${c.replaceAll('"', '""')}"`).join(",")).join("\n");
    const url = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
    const a = document.createElement("a");
    a.href = url; a.download = `report-${report.period_days}d-${new Date().toISOString().slice(0, 10)}.csv`;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast.success("CSV downloaded.");
  }

  function moveTab(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
    event.preventDefault();
    const next = (index + (event.key === "ArrowRight" ? 1 : -1) + SECTIONS.length) % SECTIONS.length;
    setSection(SECTIONS[next].key);
    document.getElementById(`report-tab-${SECTIONS[next].key}`)?.focus();
  }

  const can = (p: string) => permissions.includes(p);
  const appointmentTotal = useMemo(() => report?.appointments.reduce((total, item) => total + item.count, 0) ?? 0, [report]);
  const leadTotal = useMemo(() => report?.leads.reduce((total, item) => total + item.count, 0) ?? 0, [report]);
  const maxAppointment = Math.max(...(report?.appointments.map((item) => item.count) ?? [1]), 1);
  const funnelMax = useMemo(() => Math.max(1, ...funnel.map((f) => f.count)), [funnel]);
  const totalLeads = useMemo(() => channels.reduce((sum, c) => sum + c.leads, 0), [channels]);
  const maxService = Math.max(1, ...topServices.map((s) => s.count));
  const kpiView = useMemo(() => {
    if (!report) return null;
    const k = report.kpis;
    const fin = k.paid_minor && k.invoiced_minor && k.patients_billed ? { paid: k.paid_minor, invoiced: k.invoiced_minor, billed: k.patients_billed } : null;
    const perPatient = (paid: number, patients: number) => (patients > 0 ? paid / patients : 0);
    return {
      hero: {
        appointments: delta(k.appointments.current, k.appointments.prior),
        newPatients: delta(k.new_patients.current, k.new_patients.prior),
        leads: delta(k.leads.current, k.leads.prior),
      },
      conversion: { value: pctFmt(rate(k.conversions.current, k.leads.current)), d: pointDelta(rate(k.conversions.current, k.leads.current), rate(k.conversions.prior, k.leads.prior)) },
      showUp: { value: pctFmt(rate(k.appointments_completed.current, k.appointments.current)), d: pointDelta(rate(k.appointments_completed.current, k.appointments.current), rate(k.appointments_completed.prior, k.appointments.prior)) },
      noShow: { value: pctFmt(rate(k.no_shows.current, k.appointments.current)), d: pointDelta(rate(k.no_shows.current, k.appointments.current), rate(k.no_shows.prior, k.appointments.prior)) },
      collection: fin ? { value: pctFmt(rate(fin.paid.current, fin.invoiced.current)), d: pointDelta(rate(fin.paid.current, fin.invoiced.current), rate(fin.paid.prior, fin.invoiced.prior)) } : null,
      revPerPatient: fin ? { value: money(Math.round(perPatient(fin.paid.current, fin.billed.current)), clinicCurrency), d: delta(perPatient(fin.paid.current, fin.billed.current), perPatient(fin.paid.prior, fin.billed.prior)) } : null,
    };
  }, [report, clinicCurrency]);

  // Trends chart: one metric at a time keeps the 365-day window readable.
  const chart = useMemo(() => {
    const values = daily.map((d) => d[metric]);
    const max = Math.max(1, ...values);
    const total = values.reduce((sum, v) => sum + v, 0);
    let bestIdx = 0;
    values.forEach((v, i) => { if (v > values[bestIdx]) bestIdx = i; });
    const fmt = (v: number) => (metric === "revenue_minor" ? money(v, clinicCurrency) : String(v));
    return { values, max, total, bestIdx, fmt };
  }, [daily, metric, clinicCurrency]);

  // Care flow summary derived from the same status counts the bars show.
  const care = useMemo(() => {
    const by = (status: string) => report?.appointments.find((a) => a.status === status)?.count ?? 0;
    const total = appointmentTotal;
    const sorted = [...(report?.appointments ?? [])].sort((a, b) => b.count - a.count);
    return {
      total,
      completed: by("completed"),
      cancelled: by("cancelled"),
      noShows: by("no_show"),
      completion: rate(by("completed"), total),
      cancelRate: rate(by("cancelled"), total),
      noShowRate: rate(by("no_show"), total),
      sorted,
    };
  }, [report, appointmentTotal]);

  const queue = report?.queue;
  const queueSeenRate = rate(queue?.completed ?? 0, queue?.arrivals ?? 0);
  const queueLeftRate = rate(queue?.cancelled ?? 0, queue?.arrivals ?? 0);
  const maxQueue = Math.max(1, queue?.arrivals ?? 1, queue?.completed ?? 0, queue?.cancelled ?? 0);

  const followups = report?.operational.followups;
  const followupOpen = (followups?.overdue ?? 0) + (followups?.due_today ?? 0) + (followups?.upcoming ?? 0);
  const followupDone = rate(followups?.completed ?? 0, (followups?.completed ?? 0) + followupOpen);
  const inventory = report?.operational.inventory;
  const leadBy = (status: string) => report?.leads.find((l) => l.status === status)?.count ?? 0;
  const needsAttention = leadBy("new") + leadBy("contacted");
  const cashMethods = report?.financial?.payment_methods ?? [];
  const maxMethod = Math.max(1, ...cashMethods.map((m) => m.paid_minor));
  const cashAging = report?.financial?.aging ?? [];
  const maxAging = Math.max(1, ...cashAging.map((b) => b.outstanding_minor));

  const panelFor = (key: Section) => report && <div role="tabpanel" id={`report-panel-${key}`} aria-labelledby={`report-tab-${key}`} className="rep-tabpanel">

    {key === "trends" && <>
      <Panel eyebrow="TRENDS" title="Daily pulse" note="One metric at a time across the selected window. Charts are clinic-wide; the branch filter does not apply."
        aside={<div className="rep-seg" role="group" aria-label="Trend metric">
          {METRICS.map((m) => <button key={m.key} type="button" aria-pressed={metric === m.key} onClick={() => setMetric(m.key)}>{m.label}</button>)}
        </div>}>
        {daily.length === 0
          ? <div className="dashboard-empty"><strong>{loading ? "Loading chart data…" : "No data for this period"}</strong><span>Try a wider window or record activity first.</span></div>
          : <>
            <div className="bar-chart rep-chart" role="img" aria-label={`Daily ${METRICS.find((m) => m.key === metric)?.label.toLowerCase()} chart`}>
              {daily.map((d, i) => {
                const value = d[metric];
                const step = Math.max(1, Math.floor(daily.length / 7));
                // Keep the final label clear of the last periodic tick so they never overlap.
                const showLabel = i === 0 || i === daily.length - 1 || (i % step === 0 && daily.length - 1 - i >= Math.ceil(step / 2));
                return <div key={d.date} className="chart-bar" title={`${shortDate(d.date)} · ${chart.fmt(value)}`}
                  style={{ height: `${Math.max(4, (value / chart.max) * 100)}%` }}>
                  <span className="chart-bar-value">{metric === "revenue_minor" ? compactMoney(value, clinicCurrency) : value}</span>
                  {showLabel && <span className="chart-bar-label">{shortDate(d.date)}</span>}
                </div>;
              })}
            </div>
            <div className="rep-chart-summary">
              <div><span>Total</span><strong>{chart.fmt(chart.total)}</strong></div>
              <div><span>Daily average</span><strong>{chart.fmt(Math.round(chart.total / Math.max(1, daily.length)))}</strong></div>
              <div><span>Best day</span><strong>{daily.length ? shortDate(daily[chart.bestIdx]?.date ?? "") : "—"}</strong></div>
            </div>
          </>}
      </Panel>

      <div className="rep-grid-2">
        <Panel eyebrow="DEMAND" title="Conversion funnel" note="Leads that reached each stage; the bar is cumulative.">
          {funnel.length === 0
            ? <div className="dashboard-empty"><strong>{loading ? "Loading…" : "No funnel data"}</strong><span>Leads will populate the funnel as they arrive.</span></div>
            : <div className="funnel-chart">{funnel.map((step) => <div className="funnel-step" key={step.stage}><span className="funnel-label">{label(step.stage)}</span><div className="funnel-bar" style={{ width: `${Math.max(8, (step.count / funnelMax) * 100)}%` }}><span>{step.count}</span></div></div>)}</div>}
        </Panel>
        <Panel eyebrow="ACQUISITION" title="Lead channels" note="Where enquiries come from in this window.">
          {channels.length === 0
            ? <div className="dashboard-empty"><strong>{loading ? "Loading…" : "No channel data"}</strong><span>Channel sources appear once leads are captured.</span></div>
            : <>
              <div className="donut-chart"><svg viewBox="0 0 36 36" style={{ width: "100%", height: "100%", transform: "rotate(-90deg)" }}>{(() => { let offset = 0; return channels.map((ch, i) => { const pct = totalLeads > 0 ? (ch.leads / totalLeads) * 100 : 0; const el = <circle key={ch.channel} cx="18" cy="18" r="15.5" fill="none" stroke={channelColors[i % channelColors.length]} strokeWidth="5" strokeDasharray={`${pct} ${100 - pct}`} strokeDashoffset={-offset} />; offset += pct; return el; }); })()}</svg><div className="donut-center"><strong>{totalLeads}</strong><small>leads</small></div></div>
              <div className="donut-legend">{channels.map((ch, i) => <span key={ch.channel}><i style={{ background: channelColors[i % channelColors.length] }} />{ch.channel} ({ch.leads})</span>)}</div>
            </>}
        </Panel>
      </div>

      <Panel eyebrow="PERFORMANCE" title="Top services" note="By appointment volume in this window." aside={<span className="rep-pill">{topServices.length} service{topServices.length !== 1 ? "s" : ""}</span>}>
        {topServices.length === 0
          ? <div className="dashboard-empty"><strong>{loading ? "Loading…" : "No service data"}</strong><span>Services appear once appointments are booked.</span></div>
          : <div className="invoice-list">{topServices.map((s, i) => <article className="invoice-row" key={s.name}><div className="invoice-mark" style={{ fontSize: "0.85rem", fontWeight: 600 }}>#{i + 1}</div><div className="invoice-main"><h3>{s.name}</h3><p>{s.count} appointment{s.count !== 1 ? "s" : ""} · {money(s.revenue_minor, clinicCurrency)} revenue</p></div><div className="rep-rank" aria-hidden="true"><div className="rep-track"><span className="rep-fill" style={{ width: `${Math.max(5, (s.count / maxService) * 100)}%` }} /></div></div></article>)}</div>}
      </Panel>
    </>}

    {key === "care" && <>
      <div className="rep-stats">
        <Stat label="Appointments" value={care.total} hint={`in the last ${report.period_days} days`} />
        <Stat label="Completed" value={care.completed} hint={`${pctFmt(care.completion)} completion`} tone="good" />
        <Stat label="Cancelled" value={care.cancelled} hint={`${pctFmt(care.cancelRate)} of visits`} />
        <Stat label="No-shows" value={care.noShows} hint={`${pctFmt(care.noShowRate)} of visits`} tone={care.noShows > 0 ? "warn" : undefined} />
      </div>

      <div className="rep-grid-2">
        <Panel eyebrow="CARE FLOW" title="Appointments by state" note="Every state in the window, largest first." aside={<span className="rep-pill">{report.period_days} days</span>}>
          {care.sorted.length === 0
            ? <div className="dashboard-empty"><strong>No appointment activity</strong><span>There is no activity in this reporting window.</span></div>
            : <div className="rep-bars">{care.sorted.map((item) => <BarRow key={item.status} label={label(item.status)} value={item.count} max={maxAppointment} meta={`${item.count} · ${pctFmt(rate(item.count, care.total))}`} />)}</div>}
          <div className="report-card-links"><Link className="text-link" href="/schedule">Open Schedule <span>↗</span></Link><Link className="text-link" href="/queue">Open Queue <span>↗</span></Link></div>
        </Panel>

        <Panel eyebrow="TREATMENT PACKAGES" title="Sessions in motion" note="Packages sold inside the window and how much of each bundle is used." aside={<span className="rep-pill">{report.package_utilization.packages} packages</span>}>
          <div className="rep-package">
            <div className="rep-package-bar"><span style={{ width: `${Math.min(100, rate(report.package_utilization.sessions_used, report.package_utilization.sessions_purchased) * 100)}%` }} /></div>
            <div className="rep-bars">
              <BarRow label="Purchased" value={report.package_utilization.sessions_purchased} max={Math.max(1, report.package_utilization.sessions_purchased)} meta={String(report.package_utilization.sessions_purchased)} tone="muted" />
              <BarRow label="Used" value={report.package_utilization.sessions_used} max={Math.max(1, report.package_utilization.sessions_purchased)} meta={String(report.package_utilization.sessions_used)} />
              <BarRow label="Remaining" value={report.package_utilization.sessions_remaining} max={Math.max(1, report.package_utilization.sessions_purchased)} meta={String(report.package_utilization.sessions_remaining)} tone="soft" />
            </div>
            <small className="report-section-note">{pctFmt(rate(report.package_utilization.sessions_used, report.package_utilization.sessions_purchased))} of purchased sessions have been used.</small>
          </div>
          <div className="report-card-links"><Link className="text-link" href="/packages">Open Packages <span>↗</span></Link></div>
        </Panel>
      </div>
    </>}

    {key === "demand" && queue && <>
      <div className="rep-stats">
        <Stat label="Backlog now" value={queue.backlog} hint="waiting + in consultation" tone={queue.backlog > 0 ? "dark" : undefined} />
        <Stat label="Waiting" value={queue.waiting_now} hint="not yet called" />
        <Stat label="In consultation" value={queue.in_service_now} hint="being seen" />
        <Stat label="Avg wait" value={queue.wait_samples > 0 ? duration(queue.avg_wait_seconds) : "—"} hint={queue.wait_samples > 0 ? `from ${queue.wait_samples} visits` : "no samples yet"} />
      </div>

      <Panel eyebrow="DEMAND" title="Queue activity" note={`Live patient flow from reception, checked in during the last ${report.period_days} days.`} aside={<span className={`rep-pill${queue.backlog > 0 ? " is-warn" : ""}`}>{queue.backlog} in queue now</span>}>
        <div className="rep-bars">
          <BarRow label="Arrivals" value={queue.arrivals} max={maxQueue} meta={String(queue.arrivals)} />
          <BarRow label="Seen" value={queue.completed} max={maxQueue} meta={`${queue.completed} · ${pctFmt(queueSeenRate)}`} tone="soft" />
          <BarRow label="Left queue" value={queue.cancelled} max={maxQueue} meta={`${queue.cancelled} · ${pctFmt(queueLeftRate)}`} tone={queue.cancelled > 0 ? "warn" : "muted"} />
        </div>
        <small className="report-section-note">Throughput is seen ÷ arrivals. Backlog is point-in-time; arrivals, seen and left-queue cover the window by check-in date.</small>
        <div className="report-card-links"><Link className="text-link" href="/queue">Open Queue <span>↗</span></Link></div>
      </Panel>

      <Panel eyebrow="ACQUISITION" title="Channel conversion" note="Leads captured per source and how many became patients." aside={<span className="rep-pill">{totalLeads} leads</span>}>
        {channels.length === 0
          ? <div className="dashboard-empty"><strong>No channel data</strong><span>Leads will populate this table as they arrive.</span></div>
          : <div className="rep-table-wrap"><table className="rep-table">
            <thead><tr><th>Channel</th><th>Leads</th><th>Converted</th><th>Conversion</th></tr></thead>
            <tbody>{channels.map((ch) => <tr key={ch.channel}>
              <td>{label(ch.channel)}</td>
              <td>{ch.leads}</td>
              <td>{ch.converted}</td>
              <td><div className="rep-table-bar"><div className="rep-track"><span className="rep-fill is-soft" style={{ width: `${Math.max(ch.converted > 0 ? 3 : 0, rate(ch.converted, ch.leads) * 100)}%` }} /></div><span className="rep-value">{pctFmt(rate(ch.converted, ch.leads))}</span></div></td>
            </tr>)}</tbody>
          </table></div>}
      </Panel>
    </>}

    {key === "cash" && <Panel eyebrow="CASH POSITION" title="Collected and open" note="Cash is dated by payment date; outstanding covers every open invoice, not just this window." aside={<span className="rep-pill">authorized view</span>}>
      {report.financial ? <>
        <div className="rep-stats">
          <Stat label="Collected" value={money(report.financial.collected_minor, clinicCurrency)} hint={`payments in ${report.period_days}d`} tone="dark" />
          <Stat label="Refunds" value={money(report.financial.refunds_minor, clinicCurrency)} hint="recorded in window" tone={report.financial.refunds_minor > 0 ? "warn" : undefined} />
          <Stat label="Net collected" value={money(report.financial.net_collected_minor, clinicCurrency)} hint="collected − refunds" />
          <Stat label="Invoiced" value={money(report.financial.invoiced_minor, clinicCurrency)} hint={`${report.financial.invoices} invoices`} />
        </div>

        <div className="rep-grid-2 rep-cash-grid">
          <div>
            <h3 className="rep-subhead">Payment methods</h3>
            {cashMethods.length === 0
              ? <div className="dashboard-empty"><strong>No payments recorded</strong><span>Collections in this window will appear here.</span></div>
              : <div className="rep-bars">{cashMethods.map((m) => <BarRow key={m.method} label={label(m.method)} value={m.paid_minor} max={maxMethod} meta={money(m.paid_minor, clinicCurrency)} />)}</div>}
          </div>
          <div>
            <h3 className="rep-subhead">Outstanding aging <span className="rep-pill">{money(report.financial.outstanding_all_minor, clinicCurrency)} open</span></h3>
            {cashAging.length === 0
              ? <div className="dashboard-empty"><strong>Nothing outstanding</strong><span>Every invoice is settled.</span></div>
              : <div className="rep-bars">{cashAging.map((b) => <BarRow key={b.bucket} label={agingLabel(b.bucket)} value={b.outstanding_minor} max={maxAging} meta={`${money(b.outstanding_minor, clinicCurrency)} · ${b.invoices}`} tone={b.bucket === "90_plus" ? "warn" : undefined} />)}</div>}
          </div>
        </div>
        <small className="report-section-note">Ageing is measured from the invoice issue date. {report.financial.invoices} invoices were issued in this window; the buckets cover all {cashAging.reduce((sum, b) => sum + b.invoices, 0)} open invoices.</small>
      </> : <div className="dashboard-empty"><strong>Financial data restricted</strong><span>Your role does not include billing.read.</span></div>}
      <div className="report-card-links"><Link className="text-link" href="/billing">Open Billing <span>↗</span></Link><Link className="text-link" href="/finance">Open Finance <span>↗</span></Link></div>
    </Panel>}

    {key === "ops" && <div className="rep-grid-3">
      <Panel eyebrow="OPERATIONAL HEALTH · FOLLOW-UPS" title="Follow-up tasks" aside={<span className="rep-pill">{pctFmt(followupDone)} done</span>}>
        <div className="rep-stats rep-stats-stack">
          <Stat label="Overdue" value={followups?.overdue ?? 0} hint="past due, still open" tone={(followups?.overdue ?? 0) > 0 ? "warn" : undefined} />
          <Stat label="Due today" value={followups?.due_today ?? 0} hint="due by end of day" />
          <Stat label="Upcoming" value={followups?.upcoming ?? 0} hint="scheduled ahead" />
          <Stat label="Completed" value={followups?.completed ?? 0} hint={`in ${report.period_days}d`} tone="good" />
        </div>
        <small className="report-section-note">Open tasks by actual due date; clinic-wide, since follow-ups carry no branch.</small>
        <div className="report-card-links"><Link className="text-link" href="/operations">Open Follow-ups <span>↗</span></Link><Link className="text-link" href="/operations?status=completed">Completed <span>↗</span></Link></div>
      </Panel>

      <Panel eyebrow="OPERATIONAL HEALTH · LEADS" title="Lead pipeline" aside={<span className="rep-pill">{leadTotal} total</span>}>
        {report.leads.length === 0
          ? <div className="dashboard-empty"><strong>No lead activity</strong><span>New enquiries will appear here as they arrive.</span></div>
          : <div className="rep-stats rep-stats-stack">
            <Stat label="Need attention" value={needsAttention} hint="new + contacted" tone={needsAttention > 0 ? "warn" : undefined} />
            <Stat label="Qualified" value={leadBy("qualified")} hint="ready to book" />
            <Stat label="Converted" value={report.kpis.conversions.current} hint="linked to a patient" tone="good" />
            <Stat label="Lost" value={leadBy("lost")} hint="closed without booking" />
          </div>}
        <small className="report-section-note">A lead counts as converted once it is linked to a patient. Conversion rate is {kpiView?.conversion.value ?? "—"}.</small>
        <div className="report-card-links"><Link className="text-link" href="/leads">Open Leads <span>↗</span></Link><Link className="text-link" href="/leads?status=qualified">Qualified <span>↗</span></Link><Link className="text-link" href="/leads?status=lost">Lost <span>↗</span></Link></div>
      </Panel>

      <Panel eyebrow="OPERATIONAL HEALTH · INVENTORY" title="Stock levels" aside={<span className="rep-pill">{inventory?.tracked ?? 0} tracked</span>}>
        <div className="rep-stats rep-stats-stack">
          <Stat label="Tracked" value={inventory?.tracked ?? 0} hint="active branch products" />
          <Stat label="In stock" value={inventory?.in_stock ?? 0} hint="above reorder point" tone="good" />
          <Stat label="Low stock" value={inventory?.low_stock ?? 0} hint="at or below threshold" tone={(inventory?.low_stock ?? 0) > 0 ? "warn" : undefined} />
          <Stat label="Out of stock" value={inventory?.out_of_stock ?? 0} hint="on-hand is zero" tone={(inventory?.out_of_stock ?? 0) > 0 ? "warn" : undefined} />
        </div>
        <small className="report-section-note">On-hand per branch-product against each product&rsquo;s reorder threshold; low excludes out-of-stock.</small>
        <div className="report-card-links"><Link className="text-link" href="/inventory">Open Inventory <span>↗</span></Link></div>
      </Panel>
    </div>}

    {key === "builder" && <ReportBuilder canManage={permissions.includes("report.manage")} />}
  </div>;

  return <main className="workspace-page reports-page">
    <div className="workspace-page-header">
      <div>
        <p className="eyebrow">BUSINESS</p>
        <h1>See the clinic <em>clearly.</em></h1>
        <p className="workspace-page-intro">Trends, demand, care, cash, and the operational edges that need attention — one view.</p>
      </div>
      <div className="header-actions">
        <label className="report-period">Window
          <select value={days} onChange={(e) => setDays(e.target.value)}>
            <option value="7">Last 7 days</option>
            <option value="30">Last 30 days</option>
            <option value="90">Last 90 days</option>
            <option value="365">Last year</option>
          </select>
        </label>
        {branches.length > 1 && <label className="report-period">Branch
          <select value={branchId} onChange={(e) => setBranchId(e.target.value)}>
            <option value="">All branches</option>
            {branches.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}
          </select>
        </label>}
        {can("patient.export") && <button className="button button-secondary" disabled={!report} onClick={exportReport}>Export CSV</button>}
        <button className="button button-secondary" onClick={() => void load()} disabled={loading}>Refresh <span>↻</span></button>
      </div>
    </div>

    {error && <div className="workspace-alert" role="alert"><strong>{error}</strong><button className="ghost-button" onClick={() => void load()}>Try again <span>→</span></button></div>}

    {loading && !report && <div className="dashboard-empty" role="status"><strong>Reading the clinic signal</strong><span>Aggregating only the records in your authorized scope…</span></div>}

    {report && <>
      <div className="report-hero-grid">
        <div className="report-hero-card report-hero-dark"><span className="eyebrow">APPOINTMENTS</span><strong>{appointmentTotal}</strong><p>appointments in the last {report.period_days} days{kpiView && <> · <span className={trendCls(kpiView.hero.appointments.up)}>{kpiView.hero.appointments.label}</span></>}</p></div>
        <div className="report-hero-card"><span className="eyebrow">NEW PATIENTS</span><strong>{report.patients_created}</strong><p>new patient records created{kpiView && <> · <span className={trendCls(kpiView.hero.newPatients.up)}>{kpiView.hero.newPatients.label}</span></>}</p></div>
        <div className="report-hero-card report-hero-warm"><span className="eyebrow">LEADS</span><strong>{leadTotal}</strong><p>enquiries entering the pipeline{kpiView && <> · <span className={trendCls(kpiView.hero.leads.up)}>{kpiView.hero.leads.label}</span></>}</p></div>
      </div>

      {kpiView && <div className="analytics-grid report-kpi-grid">
        <div className="analytics-card"><p className="eyebrow">LEAD → PATIENT</p><strong>{kpiView.conversion.value}</strong><small className={trendCls(kpiView.conversion.d.up)}>{kpiView.conversion.d.label}</small></div>
        <div className="analytics-card"><p className="eyebrow">SHOW-UP RATE</p><strong>{kpiView.showUp.value}</strong><small className={trendCls(kpiView.showUp.d.up)}>{kpiView.showUp.d.label}</small></div>
        <div className="analytics-card"><p className="eyebrow">NO-SHOW RATE</p><strong>{kpiView.noShow.value}</strong><small className={trendCls(kpiView.noShow.d.up, false)}>{kpiView.noShow.d.label}</small></div>
        {kpiView.collection && <div className="analytics-card"><p className="eyebrow">COLLECTION RATE</p><strong>{kpiView.collection.value}</strong><small className={trendCls(kpiView.collection.d.up)}>{kpiView.collection.d.label}</small></div>}
        {kpiView.revPerPatient && <div className="analytics-card"><p className="eyebrow">REVENUE / PATIENT</p><strong>{kpiView.revPerPatient.value}</strong><small className={trendCls(kpiView.revPerPatient.d.up)}>{kpiView.revPerPatient.d.label}</small></div>}
      </div>}

      {branchId && <p className="report-branch-note">New patients, cash position, packages, queue demand, follow-ups and the trend charts are clinic-wide — those records carry no branch, so the branch filter does not change them. Appointments, leads and inventory are branch-filtered.</p>}

      <div className="pipeline-toolbar rep-toolbar"><div className="pipeline-tabs rep-tabs" role="tablist" aria-label="Report sections">
        {SECTIONS.map((item, index) => <button key={item.key} id={`report-tab-${item.key}`} role="tab"
          aria-selected={section === item.key} aria-controls={`report-panel-${item.key}`}
          className={section === item.key ? "active" : ""}
          onClick={() => setSection(item.key)} onKeyDown={(e) => moveTab(e, index)}>{item.label}</button>)}
      </div></div>

      {panelFor(section)}
    </>}
  </main>;
}
