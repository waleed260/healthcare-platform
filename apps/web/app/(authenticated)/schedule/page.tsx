"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import type { DragEventHandler } from "react";
import AddAppointmentDrawer from "../_lib/add-appointment-drawer";
import BlockTimeDrawer from "../_lib/block-time-drawer";
import { api, writeHeaders } from "../_lib/client";

type Appointment = { id: string; reference: string; branch_id: string; doctor_id: string | null; service_id: string | null; patient_id: string | null; patient_name: string | null; starts_at: string; ends_at: string; status: string; source?: string; version: number; series_id?: string | null; recurrence_rule?: string | null };
type Option = { id: string; name?: string; public_name?: string };
type ViewMode = "day" | "week" | "month";
type Session = { permissions?: string[]; clinic_slug?: string | null };

const statuses = ["requested", "confirmed", "arrived", "waiting", "in_consultation", "completed", "cancelled", "no_show", "rescheduled"];
const statusLabels: Record<string, string> = { requested: "Requested", confirmed: "Confirmed", arrived: "Arrived", waiting: "Waiting", in_consultation: "In consultation", completed: "Completed", cancelled: "Cancelled", no_show: "No-show", rescheduled: "Rescheduled" };
const statusClass = (status: string) => `status-${status.replaceAll("_", "-")}`;
const dateKey = (date: Date) => { const local = new Date(date); return `${local.getFullYear()}-${String(local.getMonth() + 1).padStart(2, "0")}-${String(local.getDate()).padStart(2, "0")}`; };
const dateAt = (key: string, hour = 9, minute = 0) => { const [year, month, day] = key.split("-").map(Number); const date = new Date(year, month - 1, day, hour, minute); return date; };
const addDays = (date: Date, amount: number) => { const result = new Date(date); result.setDate(result.getDate() + amount); return result; };
const startOfWeek = (date: Date) => addDays(date, -((date.getDay() + 6) % 7));
const formatDay = (date: Date, options: Intl.DateTimeFormatOptions) => new Intl.DateTimeFormat(undefined, options).format(date);
const formatTime = (value: string) => formatDay(new Date(value), { hour: "numeric", minute: "2-digit" });

function AppointmentCard({ appointment, doctorName, serviceName, onOpen, onDragStart }: { appointment: Appointment; doctorName: string; serviceName: string; onOpen: () => void; onDragStart: DragEventHandler<HTMLButtonElement> }) {
  return <button className={`calendar-appointment ${statusClass(appointment.status)}`} draggable onDragStart={onDragStart} onClick={onOpen} type="button"><strong>{formatTime(appointment.starts_at)}</strong><span>{appointment.patient_name ?? appointment.reference}</span><small>{doctorName || serviceName || statusLabels[appointment.status]}</small></button>;
}

export default function SchedulePage() {
  const [appointments, setAppointments] = useState<Appointment[]>([]);
  const [branches, setBranches] = useState<Option[]>([]);
  const [doctors, setDoctors] = useState<Option[]>([]);
  const [services, setServices] = useState<Option[]>([]);
  const [permissions, setPermissions] = useState<string[]>([]);
  const [clinicSlug, setClinicSlug] = useState("");
  const [view, setView] = useState<ViewMode>("week");
  const [cursorDate, setCursorDate] = useState(new Date());
  const [selectedBranch, setSelectedBranch] = useState("");
  const [selectedDoctor, setSelectedDoctor] = useState("");
  const [selectedService, setSelectedService] = useState("");
  const [selectedStatus, setSelectedStatus] = useState("");
  const [selected, setSelected] = useState<Appointment | null>(null);
  const [detail, setDetail] = useState<Appointment | null>(null);
  const [assignDoctor, setAssignDoctor] = useState("");
  const [rescheduleDate, setRescheduleDate] = useState("");
  const [rescheduleTime, setRescheduleTime] = useState("");
  const [reason, setReason] = useState("Schedule update");
  const [draggedId, setDraggedId] = useState<string | null>(null);
  const [scope, setScope] = useState<"single" | "series">("single");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [addApptOpen, setAddApptOpen] = useState(false);
  const [blockOpen, setBlockOpen] = useState(false);

  const can = (permission: string) => permissions.includes(permission);

  const load = useCallback(async () => {
    setLoading(true); setError(null);
    try {
      const rangeStart = view === "month" ? new Date(cursorDate.getFullYear(), cursorDate.getMonth(), 1) : view === "week" ? startOfWeek(cursorDate) : cursorDate;
      const rangeEnd = view === "month" ? new Date(cursorDate.getFullYear(), cursorDate.getMonth() + 1, 0) : view === "week" ? addDays(startOfWeek(cursorDate), 6) : cursorDate;
      const from = dateKey(rangeStart);
      const to = dateKey(rangeEnd);
      const [session, appointmentRows, branchRows, doctorRows, serviceRows] = await Promise.all([
        api<Session>("/api/v1/auth/me"),
        api<Appointment[]>(`/api/v1/appointments?limit=100&from=${from}&to=${to}${selectedBranch ? `&branch_id=${encodeURIComponent(selectedBranch)}` : ""}${selectedDoctor ? `&doctor_id=${encodeURIComponent(selectedDoctor)}` : ""}${selectedService ? `&service_id=${encodeURIComponent(selectedService)}` : ""}${selectedStatus ? `&status=${encodeURIComponent(selectedStatus)}` : ""}`),
        api<Option[]>("/api/v1/branches?limit=100"),
        api<Option[]>("/api/v1/doctors?limit=100"),
        api<Option[]>("/api/v1/services?limit=100"),
      ]);
      setPermissions(session.permissions ?? []);
      if (session.clinic_slug) setClinicSlug(session.clinic_slug);
      setAppointments(appointmentRows ?? []);
      setBranches(branchRows ?? []);
      setDoctors(doctorRows ?? []);
      setServices(serviceRows ?? []);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The schedule could not be loaded.");
    } finally { setLoading(false); }
  }, [selectedBranch, selectedDoctor, selectedService, selectedStatus, cursorDate, view]);

  useEffect(() => { void load(); }, [load]);

  const names = useMemo(() => ({
    doctor: new Map(doctors.map((item) => [item.id, item.public_name ?? item.name ?? item.id])),
    service: new Map(services.map((item) => [item.id, item.name ?? item.id])),
    branch: new Map(branches.map((item) => [item.id, item.name ?? item.id])),
  }), [branches, doctors, services]);

  const filtered = appointments;
  const days = useMemo(() => view === "day" ? [cursorDate] : view === "week" ? Array.from({ length: 7 }, (_, index) => addDays(startOfWeek(cursorDate), index)) : (() => { const first = new Date(cursorDate.getFullYear(), cursorDate.getMonth(), 1); const gridStart = startOfWeek(first); return Array.from({ length: 42 }, (_, index) => addDays(gridStart, index)); })(), [cursorDate, view]);
  const grouped = useMemo(() => { const result = new Map<string, Appointment[]>(); filtered.forEach((item) => { const key = dateKey(new Date(item.starts_at)); result.set(key, [...(result.get(key) ?? []), item]); }); return result; }, [filtered]);
  const title = view === "month" ? formatDay(cursorDate, { month: "long", year: "numeric" }) : view === "day" ? formatDay(cursorDate, { weekday: "long", month: "long", day: "numeric", year: "numeric" }) : `${formatDay(days[0], { month: "short", day: "numeric" })} – ${formatDay(days[6], { month: "short", day: "numeric", year: "numeric" })}`;
  const changePeriod = (amount: number) => setCursorDate((current) => view === "day" ? addDays(current, amount) : view === "week" ? addDays(current, amount * 7) : new Date(current.getFullYear(), current.getMonth() + amount, 1));

  const openAppointment = async (appointment: Appointment) => {
    setSelected(appointment); setScope("single"); setAssignDoctor(appointment.doctor_id ?? ""); setRescheduleDate(dateKey(new Date(appointment.starts_at))); setRescheduleTime(`${String(new Date(appointment.starts_at).getHours()).padStart(2, "0")}:${String(new Date(appointment.starts_at).getMinutes()).padStart(2, "0")}`);
    try { const loaded = await api<Appointment>(`/api/v1/appointments/${appointment.id}`); setDetail(loaded); setAssignDoctor(loaded.doctor_id ?? ""); } catch { setDetail(appointment); }
  };

  const command = async (action: string, url: string, body: object) => {
    if (!selected) return; setBusy(action); setError(null);
    try { await api(url, { method: "POST", headers: writeHeaders(), body: JSON.stringify(body) }); setSelected(null); setDetail(null); await load(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "The appointment action could not be completed."); }
    finally { setBusy(null); }
  };

  const reschedule = (appointment: Appointment, targetDate: string, targetTime: string, applyScope: "single" | "series" = "single") => { if (!can("appointment.reschedule")) return; const [hour, minute] = targetTime.split(":").map(Number); const startsAt = dateAt(targetDate, hour, minute).toISOString(); const body: Record<string, unknown> = { starts_at: startsAt, expected_version: appointment.version, reason }; if (applyScope === "series" && (detail ?? appointment).series_id) body.scope = "series"; void command("reschedule", `/api/v1/appointments/${appointment.id}/reschedule`, body); };
  const dropOnDay = (day: Date) => { if (!draggedId) return; const appointment = appointments.find((item) => item.id === draggedId); if (!appointment) return; reschedule(appointment, dateKey(day), `${String(new Date(appointment.starts_at).getHours()).padStart(2, "0")}:${String(new Date(appointment.starts_at).getMinutes()).padStart(2, "0")}`); setDraggedId(null); };
  const actionStatus = detail?.status ?? selected?.status;
  const selectedAppointment = detail ?? selected;
  return <>
    <div className="dash-content schedule-content" aria-busy={loading || busy !== null}>
      <div className="dash-topline">
        <div><p className="eyebrow">CALENDAR · SCOPED CLINIC VIEW</p><h1>Make room for <em>care.</em></h1></div>
        <div className="header-actions">
          {can("appointment.create") && <button className="button button-primary" onClick={() => setAddApptOpen(true)}>Add appointment <span>+</span></button>}
          {can("schedule.manage") && <button className="button button-secondary" onClick={() => setBlockOpen(true)}>Block time <span>▣</span></button>}
        </div>
      </div>
      <p className="schedule-intro">A working calendar for the whole appointment lifecycle. Drag a card to propose a new time, or open it for the full command drawer.</p>
      {error && <div className="workspace-alert" role="alert"><strong>{error}</strong><button className="ghost-button" onClick={() => { setError(null); void load(); }}>Try again <span>→</span></button></div>}

      <section className="calendar-toolbar">
        <div className="calendar-nav">
          <button className="icon-button" onClick={() => changePeriod(-1)} aria-label="Previous period">←</button>
          <button className="today-button" onClick={() => setCursorDate(new Date())}>Today</button>
          <button className="icon-button" onClick={() => changePeriod(1)} aria-label="Next period">→</button>
          <h2>{title}</h2>
        </div>
        <div className="view-switcher" role="group" aria-label="Calendar view">
          <button className={view === "day" ? "active" : ""} onClick={() => setView("day")}>Day</button>
          <button className={view === "week" ? "active" : ""} onClick={() => setView("week")}>Week</button>
          <button className={view === "month" ? "active" : ""} onClick={() => setView("month")}>Month</button>
        </div>
      </section>

      <section className="calendar-filters" aria-label="Appointment filters">
        <label>Branch<select value={selectedBranch} onChange={(event) => setSelectedBranch(event.target.value)}><option value="">All branches</option>{branches.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
        <label>Doctor<select value={selectedDoctor} onChange={(event) => setSelectedDoctor(event.target.value)}><option value="">All doctors</option>{doctors.map((item) => <option key={item.id} value={item.id}>{item.public_name ?? item.name}</option>)}</select></label>
        <label>Service<select value={selectedService} onChange={(event) => setSelectedService(event.target.value)}><option value="">All services</option>{services.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
        <label>Status<select value={selectedStatus} onChange={(event) => setSelectedStatus(event.target.value)}><option value="">All statuses</option>{statuses.map((status) => <option key={status} value={status}>{statusLabels[status]}</option>)}</select></label>
      </section>

      <div className="status-legend" aria-label="Appointment status legend">{statuses.map((status) => <span key={status}><i className={statusClass(status)} />{statusLabels[status]}</span>)}</div>

      <section tabIndex={0} aria-label="Schedule calendar" className={`calendar-grid calendar-${view} ${view === "month" ? "calendar-month" : ""}`}>
        <div className="calendar-weekdays">{days.slice(0, view === "month" ? 7 : days.length).map((day) => <span key={day.toISOString()}>{formatDay(day, { weekday: "short" })}</span>)}</div>
        {loading && <div className="dashboard-empty" role="status"><strong>Loading the schedule</strong><span>Checking your authorized appointments…</span></div>}
        {!loading && days.map((day) => { const key = dateKey(day); const items = grouped.get(key) ?? []; return <div className={`calendar-cell ${key === dateKey(new Date()) ? "is-today" : ""} ${view === "month" && day.getMonth() !== cursorDate.getMonth() ? "is-outside" : ""}`} key={key} onDragOver={(event) => event.preventDefault()} onDrop={() => dropOnDay(day)}><div className="calendar-cell-heading"><strong>{view === "month" ? day.getDate() : formatDay(day, { weekday: "short", month: "short", day: "numeric" })}</strong><small>{items.length ? `${items.length} booked` : "Open"}</small></div>{items.sort((a, b) => a.starts_at.localeCompare(b.starts_at)).map((appointment) => <AppointmentCard key={appointment.id} appointment={appointment} doctorName={names.doctor.get(appointment.doctor_id ?? "") ?? ""} serviceName={names.service.get(appointment.service_id ?? "") ?? ""} onOpen={() => void openAppointment(appointment)} onDragStart={() => setDraggedId(appointment.id)} />)}</div>; })}
      </section>
    </div>

    {selected && <div className="drawer-scrim" onClick={() => setSelected(null)}>
      <aside className="appointment-drawer" onClick={(event) => event.stopPropagation()} aria-label="Appointment details">
        <button className="drawer-close" onClick={() => setSelected(null)} aria-label="Close appointment details">×</button>
        <header className="appt-hero">
          <p className="eyebrow">APPOINTMENT COMMAND</p>
          <h2>{(detail ?? selected).patient_name ?? "Walk-in patient"}</h2>
          <div className="appt-hero-meta">
            <span className={`appt-status ${statusClass(actionStatus ?? "requested")}`}><i aria-hidden="true" />{statusLabels[actionStatus ?? "requested"]}</span>
            <span className="appt-ref">{(detail ?? selected).reference}</span>
            {(detail ?? selected).series_id && <span className="appt-ref">↻ {formatDay(new Date((detail ?? selected).starts_at), { weekday: "short" })} {(detail ?? selected).recurrence_rule ?? ""} series</span>}
          </div>
        </header>
        <dl className="appt-facts">
          <div className="appt-fact-wide"><dt>When</dt><dd><strong>{formatDay(new Date(detail?.starts_at ?? selected.starts_at), { weekday: "long", month: "short", day: "numeric" })}</strong><span>{formatTime(detail?.starts_at ?? selected.starts_at)} – {formatTime(detail?.ends_at ?? selected.ends_at)}</span></dd></div>
          <div><dt>Doctor</dt><dd>{names.doctor.get((detail ?? selected).doctor_id ?? "") ?? "Unassigned"}</dd></div>
          <div><dt>Service</dt><dd>{names.service.get((detail ?? selected).service_id ?? "") ?? "Service unavailable"}</dd></div>
          <div><dt>Branch</dt><dd>{names.branch.get((detail ?? selected).branch_id) ?? "Branch unavailable"}</dd></div>
          <div><dt>Patient</dt><dd>{(detail ?? selected).patient_id ? <Link className="text-link" href={`/patients/${(detail ?? selected).patient_id}`}>Open patient record <span>→</span></Link> : "No linked patient"}</dd></div>
        </dl>
        <div className="drawer-actions appt-actions">
          <section className="appt-group">
            <h3><span>01</span>Assignment</h3>
            <label>Assign doctor<select value={assignDoctor} onChange={(event) => setAssignDoctor(event.target.value)} disabled={!can("appointment.manage")}><option value="">Unassigned</option>{doctors.map((item) => <option key={item.id} value={item.id}>{item.public_name ?? item.name}</option>)}</select></label>
            <button className="button button-secondary" onClick={() => void command("assign", `/api/v1/appointments/${selected.id}/assign`, { doctor_id: assignDoctor || null, expected_version: selectedAppointment?.version ?? selected.version })} disabled={!can("appointment.manage") || busy !== null} title={!can("appointment.manage") ? "Requires appointment.manage" : undefined}>Save assignment <span>↗</span></button>
          </section>
          {(actionStatus === "requested" || actionStatus === "confirmed" || (["waiting", "in_consultation", "completed"].includes(actionStatus ?? "") && Boolean((detail ?? selected).patient_id))) && <section className="appt-group">
            <h3><span>02</span>Next step</h3>
            {actionStatus === "requested" && <button className="button button-primary" onClick={() => void command("approve", `/api/v1/appointments/${selected.id}/approve`, { expected_version: (detail ?? selected).version })} disabled={!can("appointment.approve") || busy !== null} title={!can("appointment.approve") ? "Requires appointment.approve" : undefined}>Approve <span>✓</span></button>}
            {actionStatus === "confirmed" && <button className="button button-primary" onClick={() => void command("check-in", `/api/v1/operations/queue/check-in`, { appointment_id: selected.id, expected_version: (detail ?? selected).version })} disabled={!can("queue.manage") || busy !== null} title={!can("queue.manage") ? "Requires queue.manage" : undefined}>Check in <span>→</span></button>}
            {["waiting", "in_consultation", "completed"].includes(actionStatus ?? "") && (detail ?? selected).patient_id && <Link className="button button-secondary" href={`/encounters?start=1&appointment_id=${selected.id}&patient_id=${(detail ?? selected).patient_id}&doctor_id=${(detail ?? selected).doctor_id ?? ""}&type=general`}>Start encounter <span>→</span></Link>}
          </section>}
          {["requested", "confirmed"].includes(actionStatus ?? "") && <section className="appt-group">
            <h3><span>03</span>Reschedule</h3>
            <div className="appt-grid">
              <label>Date<input type="date" aria-label="Reschedule date" value={rescheduleDate} onChange={(event) => setRescheduleDate(event.target.value)} disabled={!can("appointment.reschedule")} /></label>
              <label>Time<input type="time" aria-label="Reschedule time" value={rescheduleTime} onChange={(event) => setRescheduleTime(event.target.value)} disabled={!can("appointment.reschedule")} /></label>
              <label className="appt-span">Reason<input aria-label="Reschedule reason" value={reason} onChange={(event) => setReason(event.target.value)} disabled={!can("appointment.reschedule")} /></label>
            </div>
            {(detail ?? selected).series_id && <label>Applies to<select aria-label="Series scope" value={scope} onChange={(event) => setScope(event.target.value as "single" | "series")}><option value="single">This appointment only</option><option value="series">This and all future in series</option></select></label>}
            <button className="button button-secondary" onClick={() => reschedule(detail ?? selected, rescheduleDate, rescheduleTime, scope)} disabled={!can("appointment.reschedule") || busy !== null} title={!can("appointment.reschedule") ? "Requires appointment.reschedule" : undefined}>Reschedule <span>↗</span></button>
          </section>}
          {["requested", "confirmed"].includes(actionStatus ?? "") && <div className="appt-danger"><button className="text-control danger-control" onClick={() => void command("cancel", `/api/v1/appointments/${selected.id}/cancel`, { expected_version: (detail ?? selected).version, reason_code: "staff_request", note: "Cancelled from schedule", ...(scope === "series" && (detail ?? selected).series_id ? { scope: "series" } : {}) })} disabled={!can("appointment.cancel") || busy !== null}>{scope === "series" && (detail ?? selected).series_id ? "Cancel series" : "Cancel appointment"}</button></div>}
          {!can("appointment.approve") && actionStatus === "requested" && <p className="drawer-note">Approve is disabled because this session lacks appointment.approve.</p>}
          {!can("appointment.reschedule") && <p className="drawer-note">Reschedule is disabled because this session lacks appointment.reschedule.</p>}
        </div>
      </aside>
    </div>}

    {clinicSlug && <AddAppointmentDrawer open={addApptOpen} onClose={() => setAddApptOpen(false)} clinicSlug={clinicSlug} onCreated={() => void load()} />}
    <BlockTimeDrawer open={blockOpen} onClose={() => setBlockOpen(false)} onCreated={() => void load()} />
  </>;
}
