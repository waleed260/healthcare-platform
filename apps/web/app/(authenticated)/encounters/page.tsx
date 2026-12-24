"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { FormEvent, KeyboardEvent as ReactKeyboardEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, apiPage, errorMessage, writeHeaders } from "../_lib/client";
import { useToast } from "../_lib/toast";
import { useConfirm } from "../_lib/confirm";
import DataTable, { type Column } from "../_lib/data-table";
import AddPatientDrawer from "../_lib/add-patient-drawer";

type Encounter = {
  id: string; patient_id: string; patient_name: string; appointment_id: string | null;
  doctor_id: string; doctor_name: string; branch_id: string | null;
  encounter_type: string; status: string; chief_complaint: string | null;
  diagnosis: string | null; finalized_at: string | null;
  created_at: string; updated_at: string; version: number;
  token_number: number | null;
};
type Doctor = { id: string; public_name: string };
type Patient = { id: string; full_name: string; mrn: string | null };

const encounterTypes = ["general", "emergency", "dental", "dermatology", "hair", "skin", "follow_up", "procedure"] as const;
const statusLabels: Record<string, string> = {
  all: "All", draft: "Draft", in_progress: "In Progress", ready_for_discharge: "Ready", discharged: "Discharged", finalized: "Finalized", referred: "Referred", transferred: "Transferred",
};
const statusLabel = (v: string) => statusLabels[v] ?? v.charAt(0).toUpperCase() + v.slice(1);
// Guard date formatting: a missing/invalid date must not throw and white-screen the page.
const fmtDate = (v: string) => { const d = new Date(v); return Number.isNaN(d.getTime()) ? "—" : new Intl.DateTimeFormat(undefined, { dateStyle: "medium" }).format(d); };
const fmtDateTime = (v: string) => { const d = new Date(v); return Number.isNaN(d.getTime()) ? "—" : new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(d); };
const typeLabel = (v: string) => v.replaceAll("_", " ").replace(/\b\w/g, (c) => c.toUpperCase());
const statusToClass = (s: string) => `pipeline-status status-${s.replaceAll("_", "-")}`;
const filterTabs = ["all", "draft", "in_progress", "ready_for_discharge", "discharged", "finalized"];

export default function EncountersPage() {
  const toast = useToast();
  const confirm = useConfirm();
  const searchParams = useSearchParams();

  const [encounters, setEncounters] = useState<Encounter[]>([]);
  const [doctors, setDoctors] = useState<Doctor[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<string>("all");
  const [showForm, setShowForm] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [selectedKeys, setSelectedKeys] = useState<Set<string>>(new Set());

  const [patientSearch, setPatientSearch] = useState("");
  const [patientResults, setPatientResults] = useState<Patient[]>([]);
  const [selectedPatient, setSelectedPatient] = useState<Patient | null>(null);
  const [selectedDoctor, setSelectedDoctor] = useState("");
  const [encType, setEncType] = useState<string>("general");
  const [complaint, setComplaint] = useState("");
  const [appointmentId, setAppointmentId] = useState<string | null>(null);
  const [apptBranchId, setApptBranchId] = useState<string | null>(null);
  const [showAddPatient, setShowAddPatient] = useState(false);
  const [lastEncounter, setLastEncounter] = useState<Encounter | null>(null);
  const [suggestions, setSuggestions] = useState<{ label: string; kind: "patient" | "doctor" }[]>([]);
  const [showSuggestions, setShowSuggestions] = useState(false);
  const [activeSuggestion, setActiveSuggestion] = useState(-1);
  const searchBoxRef = useRef<HTMLDivElement>(null);

  const startHandled = useRef(false);
  useEffect(() => {
    if (startHandled.current) return;
    if (searchParams.get("start") !== "1") return;
    // Wait for the doctor list so the <select> renders the inherited option.
    if (doctors.length === 0) return;
    startHandled.current = true;
    setShowForm(true);
    const apptId = searchParams.get("appointment_id");
    const urlDoctorId = searchParams.get("doctor_id");
    const patientId = searchParams.get("patient_id");
    const urlType = searchParams.get("type");
    if (apptId) setAppointmentId(apptId);
    if (urlDoctorId && doctors.some((d) => d.id === urlDoctorId)) setSelectedDoctor(urlDoctorId);
    if (urlType && encounterTypes.includes(urlType as typeof encounterTypes[number])) setEncType(urlType);
    if (patientId) {
      void api<Patient>(`/api/v1/patients/${patientId}`).then((p) => {
        if (p) setSelectedPatient(p);
      }).catch(() => {});
    }
    // Always fetch the appointment as source of truth; URL params are hints only.
    if (apptId) {
      void api<{ doctor_id?: string; patient_id?: string; branch_id?: string; policy_snapshot?: Record<string, unknown> }>(`/api/v1/appointments/${apptId}`).then((a) => {
        if (!a) return;
        if (a.doctor_id && doctors.some((d) => d.id === a.doctor_id)) setSelectedDoctor(a.doctor_id);
        if (a.branch_id) setApptBranchId(a.branch_id);
        if (!patientId && a.patient_id) {
          void api<Patient>(`/api/v1/patients/${a.patient_id}`).then((p) => { if (p) setSelectedPatient(p); }).catch(() => {});
        }
        const at = a.policy_snapshot?.appointment_type;
        if (typeof at === "string" && encounterTypes.includes(at as typeof encounterTypes[number])) setEncType(at);
      }).catch(() => {});
    }
  }, [searchParams, doctors]);

  const loadEncounters = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const params = new URLSearchParams({ limit: "100" });
      if (filter !== "all") params.set("status", filter);
      const page = await apiPage<Encounter>(`/api/v1/encounters?${params.toString()}`);
      setEncounters(page.data);
    } catch (reason) {
      setError(errorMessage(reason, "Could not load encounters."));
    } finally {
      setLoading(false);
    }
  }, [filter]);

  useEffect(() => { void loadEncounters(); }, [loadEncounters]);

  useEffect(() => {
    void api<Doctor[]>("/api/v1/doctors?limit=100").then((d) => setDoctors(d ?? [])).catch(() => {});
  }, []);

  useEffect(() => {
    if (!selectedPatient) { setLastEncounter(null); return; }
    void apiPage<Encounter>(`/api/v1/encounters?patient_id=${selectedPatient.id}&limit=1`)
      .then((p) => {
        const last = p.data[0] ?? null;
        setLastEncounter(last);
        if (!last || appointmentId) return;
        if (!selectedDoctor && doctors.some((d) => d.id === last.doctor_id)) setSelectedDoctor(last.doctor_id);
        if (encType === "general" && encounterTypes.includes(last.encounter_type as typeof encounterTypes[number])) setEncType(last.encounter_type);
      })
      .catch(() => setLastEncounter(null));
  }, [selectedPatient, doctors, appointmentId, selectedDoctor, encType]);

  useEffect(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) { setSuggestions([]); setShowSuggestions(false); return; }
    const seen = new Set<string>();
    const local: { label: string; kind: "patient" | "doctor" }[] = [];
    const add = (label: string, kind: "patient" | "doctor") => {
      const key = label.toLowerCase();
      if (!label || seen.has(key) || !key.startsWith(q)) return;
      seen.add(key);
      local.push({ label, kind });
    };
    for (const e of encounters) {
      add(e.patient_name, "patient");
      add(e.doctor_name, "doctor");
    }
    setSuggestions(local.slice(0, 8));
    if (q.length < 2) return;
    let cancelled = false;
    const timer = setTimeout(() => {
      api<Patient[]>(`/api/v1/patients?search=${encodeURIComponent(searchQuery.trim())}&limit=8`)
        .then((rows) => {
          if (cancelled) return;
          for (const p of rows ?? []) add(p.full_name, "patient");
          setSuggestions(local.slice(0, 8));
        })
        .catch(() => {});
    }, 250);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [searchQuery, encounters]);

  useEffect(() => {
    if (!showSuggestions) return;
    const onPointerDown = (event: MouseEvent) => {
      if (searchBoxRef.current && !searchBoxRef.current.contains(event.target as Node)) setShowSuggestions(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    return () => document.removeEventListener("mousedown", onPointerDown);
  }, [showSuggestions]);

  function pickSuggestion(s: { label: string; kind: "patient" | "doctor" }) {
    setSearchQuery(s.label);
    setShowSuggestions(false);
    setActiveSuggestion(-1);
  }

  function onSearchKeyDown(event: ReactKeyboardEvent<HTMLInputElement>) {
    if (!showSuggestions || suggestions.length === 0) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActiveSuggestion((i) => (i + 1) % suggestions.length);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActiveSuggestion((i) => (i <= 0 ? suggestions.length - 1 : i - 1));
    } else if (event.key === "Enter") {
      if (activeSuggestion >= 0) { event.preventDefault(); pickSuggestion(suggestions[activeSuggestion]); }
    } else if (event.key === "Escape") {
      setShowSuggestions(false);
      setActiveSuggestion(-1);
    }
  }

  async function searchPatients(q: string) {
    setPatientSearch(q);
    if (q.length < 2) { setPatientResults([]); return; }
    try {
      const rows = await api<Patient[]>(`/api/v1/patients?search=${encodeURIComponent(q)}&limit=10`);
      setPatientResults(rows ?? []);
    } catch { setPatientResults([]); }
  }

  async function createEncounter(e: FormEvent) {
    e.preventDefault();
    if (!selectedPatient) { toast.error("Select a patient."); return; }
    if (!selectedDoctor) { toast.error("Select a doctor."); return; }
    setBusy("create");
    try {
      const body: Record<string, unknown> = { patient_id: selectedPatient.id, doctor_id: selectedDoctor, encounter_type: encType };
      if (complaint.trim()) body.chief_complaint = complaint.trim();
      if (appointmentId) body.appointment_id = appointmentId;
      if (apptBranchId) body.branch_id = apptBranchId;
      const result = await api<{ id: string }>("/api/v1/encounters", { method: "POST", headers: writeHeaders(), body: JSON.stringify(body) });
      toast.success("Encounter created.");
      setShowForm(false); setSelectedPatient(null); setPatientSearch(""); setComplaint(""); setAppointmentId(null); setApptBranchId(null);
      if (result?.id) { window.location.href = `/encounters/${result.id}`; } else { await loadEncounters(); }
    } catch (reason) { toast.error(errorMessage(reason, "Could not create encounter.")); }
    finally { setBusy(null); }
  }

  async function deleteEncounter(enc: Encounter) {
    const yes = await confirm({ message: `Delete encounter for ${enc.patient_name}?`, danger: true });
    if (!yes) return;
    setBusy(enc.id);
    try {
      await api(`/api/v1/encounters/${enc.id}`, { method: "DELETE", headers: writeHeaders() });
      toast.success("Encounter removed.");
      await loadEncounters();
    } catch (reason) { toast.error(errorMessage(reason, "Could not delete.")); }
    finally { setBusy(null); }
  }

  async function bulkDeleteDrafts() {
    const drafts = encounters.filter((e) => e.status === "draft" && selectedKeys.has(e.id));
    if (drafts.length === 0) { toast.error("No draft encounters selected."); return; }
    const yes = await confirm({ message: `Delete ${drafts.length} draft encounter${drafts.length === 1 ? "" : "s"}?`, danger: true });
    if (!yes) return;
    setBusy("bulk");
    let done = 0;
    for (const enc of drafts) {
      try {
        await api(`/api/v1/encounters/${enc.id}`, { method: "DELETE", headers: writeHeaders() });
        done++;
      } catch { /* continue */ }
    }
    setBusy(null);
    setSelectedKeys(new Set());
    toast.success(`${done} draft${done === 1 ? "" : "s"} deleted.`);
    await loadEncounters();
  }

  const counts: Record<string, number> = {};
  for (const e of encounters) counts[e.status] = (counts[e.status] ?? 0) + 1;

  const filtered = useMemo(() => {
    if (!searchQuery.trim()) return encounters;
    const q = searchQuery.toLowerCase();
    return encounters.filter((e) =>
      e.patient_name.toLowerCase().includes(q) ||
      e.doctor_name.toLowerCase().includes(q) ||
      (e.chief_complaint && e.chief_complaint.toLowerCase().includes(q)) ||
      (e.diagnosis && e.diagnosis.toLowerCase().includes(q))
    );
  }, [encounters, searchQuery]);

  const encCols: Column<Encounter>[] = useMemo(() => [
    { key: "patient", header: "Patient", width: "1fr", sortable: true, sortFn: (a, b) => a.patient_name.localeCompare(b.patient_name), render: (enc) => (
      <div className="enc-cell-main">
        <div className="enc-cell-top">
          {enc.token_number != null && <span className="enc-token">#{enc.token_number}</span>}
          <Link href={`/encounters/${enc.id}`} className="enc-patient-link">{enc.patient_name}</Link>
          <span className={statusToClass(enc.status)}>{statusLabel(enc.status)}</span>
          <span className="enc-type">{typeLabel(enc.encounter_type)}</span>
        </div>
        {enc.chief_complaint && <p className="enc-complaint">{enc.chief_complaint.slice(0, 100)}</p>}
        <div className="enc-meta">
          <span>Dr. {enc.doctor_name}</span>
          {enc.diagnosis && <span>Dx: {enc.diagnosis.slice(0, 40)}</span>}
          <span>{fmtDateTime(enc.created_at)}</span>
          {enc.finalized_at && <span>Finalized {fmtDate(enc.finalized_at)}</span>}
        </div>
      </div>
    )},
    { key: "actions", header: "Actions", width: "auto", srOnly: true, render: (enc) => (
      <div className="enc-actions">
        <Link className="button button-secondary enc-action-btn" href={`/encounters/${enc.id}`}>{["finalized", "discharged"].includes(enc.status) ? "View" : "Edit"}</Link>
        {!["finalized", "discharged"].includes(enc.status) && (
          <button className="ghost-button enc-action-btn danger-control" type="button" onClick={() => void deleteEncounter(enc)}>Delete</button>
        )}
      </div>
    )},
  ], []);

  return (
    <div className="dash-content">
      <div className="dash-topline">
        <div>
          <h1>Encounters</h1>
        </div>
        <div className="header-actions">
          <button className="button button-primary" type="button" onClick={() => setShowForm((v) => !v)}>{showForm ? "Close" : "New encounter"} <span>＋</span></button>
        </div>
      </div>

      {error && <div className="workspace-alert" role="alert"><strong>{error}</strong></div>}

      <div className="billing-summary">
        <div><span className="eyebrow">DRAFTS</span><strong className={counts.draft ? "enc-count-warn" : ""}>{counts.draft ?? 0}</strong></div>
        <div><span className="eyebrow">IN PROGRESS</span><strong>{counts.in_progress ?? 0}</strong></div>
        <div><span className="eyebrow">DISCHARGED</span><strong>{counts.discharged ?? 0}</strong></div>
        <div><span className="eyebrow">TOTAL</span><strong>{encounters.length}</strong></div>
      </div>

      <div className="pipeline-toolbar enc-toolbar">
        <div className="pipeline-tabs" role="tablist">
          {filterTabs.map((s) => (
            <button key={s} className={filter === s ? "active" : ""} onClick={() => setFilter(s)}>{statusLabel(s)}</button>
          ))}
        </div>
        <div className="enc-search-wrap" ref={searchBoxRef}>
          <input
            type="search"
            className="enc-search"
            value={searchQuery}
            onChange={(e) => { setSearchQuery(e.target.value); setShowSuggestions(true); setActiveSuggestion(-1); }}
            onFocus={() => setShowSuggestions(true)}
            onKeyDown={onSearchKeyDown}
            placeholder="Search patient, doctor, complaint…"
            aria-label="Search encounters"
            role="combobox"
            aria-autocomplete="list"
            aria-expanded={showSuggestions && suggestions.length > 0}
            aria-controls="enc-search-suggestions"
            aria-activedescendant={activeSuggestion >= 0 ? `enc-suggestion-${activeSuggestion}` : undefined}
          />
          {showSuggestions && suggestions.length > 0 && (
            <div className="enc-suggestions" id="enc-search-suggestions" role="listbox">
              {suggestions.map((s, index) => (
                <button
                  key={`${s.kind}-${s.label}`}
                  id={`enc-suggestion-${index}`}
                  type="button"
                  role="option"
                  aria-selected={index === activeSuggestion}
                  className={index === activeSuggestion ? "is-active" : ""}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => pickSuggestion(s)}
                >
                  <span className="enc-suggestion-label">{s.label}</span>
                  <span className="enc-suggestion-kind">{s.kind === "patient" ? "Patient" : "Doctor"}</span>
                </button>
              ))}
            </div>
          )}
        </div>
      </div>

      {showForm && (
        <form className="surface-card enc-form" onSubmit={(e) => void createEncounter(e)}>
          <div className="surface-card-heading">
            <div>
              <p className="eyebrow">NEW ENCOUNTER</p>
              <h2>Start documentation</h2>
              <p className="enc-form-hint">Pick the patient, assign the doctor and note the chief complaint to open a draft encounter.</p>
            </div>
            <button className="button button-secondary" type="button" onClick={() => setShowForm(false)}>Close</button>
          </div>
          <div className="drawer-form enc-form-fields">
            <label>
              Patient
              <span className="drawer-note">required</span>
              {selectedPatient ? (
                <>
                  <div className="enc-selected-patient">
                    <strong>{selectedPatient.full_name}</strong>
                    {selectedPatient.mrn && <span className="enc-mrn">MRN: {selectedPatient.mrn}</span>}
                    <button className="ghost-button" type="button" onClick={() => { setSelectedPatient(null); setPatientSearch(""); setLastEncounter(null); }}>Change</button>
                  </div>
                  {lastEncounter ? (
                    <div className="enc-last-visit">
                      Last visit {fmtDateTime(lastEncounter.created_at)} with <strong>{lastEncounter.doctor_name}</strong> · {typeLabel(lastEncounter.encounter_type)} · {statusLabel(lastEncounter.status)}{lastEncounter.chief_complaint ? ` — ${lastEncounter.chief_complaint}` : ""}
                      <Link href={`/encounters/${lastEncounter.id}`} className="enc-d-hint-link">Open previous encounter →</Link>
                    </div>
                  ) : (
                    <span className="enc-empty-visit">No previous encounters for this patient.</span>
                  )}
                </>
              ) : (
                <>
                  <input value={patientSearch} onChange={(e) => void searchPatients(e.target.value)} placeholder="Search patient by name…" />
                  {patientResults.length > 0 && (
                    <div className="enc-patient-dropdown">
                      <div className="enc-dropdown-hint">Click to select</div>
                      {patientResults.map((p) => (
                        <button key={p.id} type="button" className="enc-dropdown-item" onClick={() => { setSelectedPatient(p); setPatientResults([]); }}>
                          {p.full_name} {p.mrn && <span className="enc-mrn">· {p.mrn}</span>}
                        </button>
                      ))}
                    </div>
                  )}
                  {patientSearch.length >= 2 && patientResults.length === 0 && (
                    <span className="enc-no-results">No patients found for &ldquo;{patientSearch}&rdquo;</span>
                  )}
                  <button className="enc-add-patient" type="button" onClick={() => setShowAddPatient(true)}>＋ Add new patient (name, phone, email)</button>
                </>
              )}
            </label>
            <div className="drawer-form-row drawer-form-row-2">
              <label>Doctor
                <span className="drawer-note">required</span>
                <select required value={selectedDoctor} onChange={(e) => setSelectedDoctor(e.target.value)}>
                  <option value="">Select doctor</option>
                  {doctors.map((d) => <option key={d.id} value={d.id}>{d.public_name}</option>)}
                </select>
              </label>
              <label>Type
                <span className="drawer-note">optional</span>
                <select value={encType} onChange={(e) => setEncType(e.target.value)}>
                  {encounterTypes.map((t) => <option key={t} value={t}>{typeLabel(t)}</option>)}
                </select>
              </label>
            </div>
            <label>Chief complaint
              <span className="drawer-note">optional — the patient&apos;s own words</span>
              <textarea className="enc-complaint-input" value={complaint} onChange={(e) => setComplaint(e.target.value)} placeholder="Patient's chief complaint" rows={5} />
            </label>
            <div className="enc-form-actions">
              <button className="button button-primary" type="submit" disabled={busy === "create"}>{busy === "create" ? "Creating…" : "Create encounter"} <span>→</span></button>
            </div>
          </div>
        </form>
      )}

      <section className="surface-card">
        <div className="surface-card-heading"><div><h2>{filter === "all" ? "All encounters" : statusLabel(filter)}</h2></div><span className="muted-mono">{filtered.length} RECORDS</span></div>
        <DataTable
          columns={encCols}
          rows={filtered}
          rowKey={(e) => e.id}
          loading={loading}
          skeletonRows={5}
          selectable
          selectedKeys={selectedKeys}
          onSelectionChange={setSelectedKeys}
          emptyTitle={searchQuery ? "No matching encounters" : "No encounters"}
          emptyBody={searchQuery ? "Try a different search." : "Create one to start documenting."}
        />
        {selectedKeys.size > 0 && (
          <div className="bulk-bar">
            <strong>{selectedKeys.size} selected</strong>
            <button type="button" disabled={busy === "bulk"} onClick={() => void bulkDeleteDrafts()}>{busy === "bulk" ? "Deleting…" : "Delete drafts"}</button>
            <button type="button" onClick={() => setSelectedKeys(new Set())}>Clear</button>
          </div>
        )}
      </section>
      <AddPatientDrawer open={showAddPatient} onClose={() => setShowAddPatient(false)} onCreated={(p) => { setSelectedPatient({ id: p.id, full_name: p.full_name, mrn: null }); setPatientResults([]); setPatientSearch(""); setShowAddPatient(false); }} />
    </div>
  );
}
