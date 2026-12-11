"use client";

import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { api, csrfToken, errorMessage, label, money, patch, post, writeHeaders } from "../_lib/client";
import Drawer from "../_lib/drawer";
import { useToast } from "../_lib/toast";
import { useConfirm } from "../_lib/confirm";
import { useClinicCurrency } from "../_lib/clinic-context";

type Session = { user_id?: string; permissions?: string[] };
type Service = { id: string; name: string; category: string | null; short_description: string | null; full_description: string | null; duration_minutes: number; buffer_before_minutes: number; buffer_after_minutes: number; price_mode: string; amount_minor: number | null; currency: string | null; approval_mode: string; visibility: string; status: string; version: number };
type ServiceTemplate = { id: string; name: string; category: string | null; specialty_code: string | null; duration_minutes: number; amount_minor: number | null; currency: string | null };
type Branch = { id: string; code: string; name: string; timezone: string; phone: string | null; status: string; version: number };
type StaffUser = { id: string; display_name: string; normalized_email: string; status: string; last_login_at: string | null; version: number; archived_at?: string | null; roles?: { id: string; name: string }[]; branch_scopes?: { id: string; name: string }[] };
type Role = { id: string; name: string; is_system: boolean; customized?: boolean; permissions: { code: string }[] };
type Specialty = { id: string; code: string; name: string; description: string | null; enabled?: boolean; status?: string };
type Upgrade = { id: string; kind: string; target_code: string; message: string | null; status: string; decision_note: string | null; created_at: string };
type Invitation = { id: string; email: string; role_name?: string | null; status: string; created_at: string; expires_at?: string | null };
type InvitationLink = { setup_url: string; email: string; role_name: string };
type AccessRequest = { id: string; email: string; display_name: string | null; requested_role: string | null; reason: string | null; status: string; created_at: string; decided_at: string | null; version: number };
type FeatureLimit = { feature: string; current_usage: number; limit_value: number };
type Subscription = { id: string; code: string; name: string; status: string; starts_at: string | null; ends_at: string | null } | null;
type ClinicProfile = { id: string; name: string; logo_media_id: string | null; address_line: string | null; phone: string | null; email: string | null; version: number };

const TABS = [
  { id: "clinic", label: "Clinic", permission: "clinic.read" },
  { id: "services", label: "Services", permission: "service.read" },
  { id: "staff", label: "Staff", permission: "staff.read" },
  { id: "access-requests", label: "Access requests", permission: "staff.manage" },
  { id: "roles", label: "Roles", permission: "staff.read" },
  { id: "modules", label: "Specialties & Plan", permission: "clinic.read" },
] as const;
type Tab = (typeof TABS)[number]["id"];
const TAB_IDS: readonly Tab[] = TABS.map((t) => t.id);

const SERVICE_CATEGORIES = ["General", "Skin", "Hair", "Dental", "Dermatology", "Laser", "Injectable", "Surgery", "Consultation", "Lab", "Imaging"];

// Must match the backend StaffInvitationCreate allowlist (owner excluded).
const INVITABLE_ROLES = ["receptionist", "doctor", "website_editor", "manager"] as const;
const INVITE_STATUS_TONE: Record<string, string> = { pending: "contacted", consumed: "paid", expired: "void", revoked: "void" };

export default function ManagePage() {
  const clinicCurrency = useClinicCurrency();
  const router = useRouter();
  const searchParams = useSearchParams();
  const urlTab = searchParams.get("tab");
  const initialTab: Tab = (TAB_IDS as readonly string[]).includes(urlTab ?? "") ? (urlTab as Tab) : "services";

  const [permissions, setPermissions] = useState<string[]>([]);
  const [tab, setTab] = useState<Tab>(initialTab);
  const [services, setServices] = useState<Service[]>([]);
  const [templates, setTemplates] = useState<ServiceTemplate[]>([]);
  const [branches, setBranches] = useState<Branch[]>([]);
  const [staff, setStaff] = useState<StaffUser[]>([]);
  const [removedStaff, setRemovedStaff] = useState<StaffUser[]>([]);
  const [roles, setRoles] = useState<Role[]>([]);
  const [specialties, setSpecialties] = useState<Specialty[]>([]);
  const [upgrades, setUpgrades] = useState<Upgrade[]>([]);
  const [invitations, setInvitations] = useState<Invitation[]>([]);
  const [accessRequests, setAccessRequests] = useState<AccessRequest[]>([]);
  const [approveReq, setApproveReq] = useState<AccessRequest | null>(null);
  const [featureLimits, setFeatureLimits] = useState<FeatureLimit[]>([]);
  const [subscription, setSubscription] = useState<Subscription>(null);
  const [clinic, setClinic] = useState<ClinicProfile | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [serviceDrawer, setServiceDrawer] = useState(false);
  const [editService, setEditService] = useState<Service | null>(null);
  const [importDrawer, setImportDrawer] = useState(false);
  const [staffDrawer, setStaffDrawer] = useState(false);
  const [staffDetail, setStaffDetail] = useState<StaffUser | null>(null);
  const [roleDetail, setRoleDetail] = useState<Role | null>(null);
  const [roleDrawer, setRoleDrawer] = useState(false);
  const [editRole, setEditRole] = useState<Role | null>(null);
  const [allPermissions, setAllPermissions] = useState<{ code: string; description: string }[]>([]);

  const [inviteLink, setInviteLink] = useState<InvitationLink | null>(null);
  const [inviteRole, setInviteRole] = useState<string>("receptionist");
  const [inviting, setInviting] = useState(false);
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");
  const inviteLinkInput = useRef<HTMLInputElement>(null);

  const [currentUserId, setCurrentUserId] = useState<string | null>(null);
  const [serviceFilter, setServiceFilter] = useState<string>("all");
  const [serviceSearch, setServiceSearch] = useState("");

  const toast = useToast();
  const confirm = useConfirm();
  const can = useCallback((permission: string) => permissions.includes(permission), [permissions]);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const session = await api<Session>("/api/v1/auth/me");
      const granted = session.permissions ?? [];
      setPermissions(granted);
      if (session.user_id) setCurrentUserId(session.user_id);
      const has = (code: string) => granted.includes(code);
      const [serviceRows, branchRows, staffRows, roleRows, specialtyRows, upgradeRows, templateRows, inviteRows, limitRows, subscriptionRow, permRows, accessRequestRows, removedRows, clinicRow] = await Promise.all([
        has("service.read") ? api<Service[]>("/api/v1/services?limit=100&include_archived=true") : Promise.resolve([]),
        has("branch.read") ? api<Branch[]>("/api/v1/branches?limit=100") : Promise.resolve([]),
        has("staff.read") ? api<StaffUser[]>("/api/v1/staff/users?limit=100") : Promise.resolve([]),
        has("staff.read") ? api<Role[]>("/api/v1/staff/roles?limit=100") : Promise.resolve([]),
        has("specialty.read") ? api<Specialty[]>("/api/v1/specialties/library") : Promise.resolve([]),
        has("clinic.read") ? api<Upgrade[]>("/api/v1/upgrade-requests") : Promise.resolve([]),
        has("service.manage") ? api<ServiceTemplate[]>("/api/v1/catalog/service-templates?limit=100").catch(() => []) : Promise.resolve([]),
        has("staff.manage") ? api<Invitation[]>("/api/v1/staff/invitations?limit=50").catch(() => []) : Promise.resolve([]),
        has("clinic.read") ? api<FeatureLimit[]>("/api/v1/governance/feature-limits").catch(() => []) : Promise.resolve([]),
        has("admin.plan.manage") ? api<Subscription>("/api/v1/governance/subscription").catch(() => null) : Promise.resolve(null),
        has("staff.read") ? api<{ code: string; description: string }[]>("/api/v1/staff/permissions").catch(() => []) : Promise.resolve([]),
        has("staff.manage") ? api<AccessRequest[]>("/api/v1/staff/access-requests?status=pending").catch(() => []) : Promise.resolve([]),
        has("staff.read") ? api<StaffUser[]>("/api/v1/staff/users?limit=100&archived=true").catch(() => []) : Promise.resolve([]),
        has("clinic.read") ? api<ClinicProfile>("/api/v1/clinic").catch(() => null) : Promise.resolve(null),
      ]);
      setServices(serviceRows ?? []);
      setBranches(branchRows ?? []);
      setStaff(staffRows ?? []);
      setRoles(roleRows ?? []);
      setSpecialties(specialtyRows ?? []);
      setUpgrades(upgradeRows ?? []);
      setTemplates(templateRows ?? []);
      setInvitations(inviteRows ?? []);
      setFeatureLimits(limitRows ?? []);
      setSubscription(subscriptionRow ?? null);
      setAllPermissions(permRows ?? []);
      setAccessRequests(accessRequestRows ?? []);
      setRemovedStaff(removedRows ?? []);
      setClinic(clinicRow ?? null);
    } catch (reason) {
      setError(errorMessage(reason, "The admin panel could not be loaded."));
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const visibleTabs = useMemo(() => TABS.filter((item) => permissions.length === 0 || can(item.permission)), [can, permissions.length]);

  const selectTab = useCallback((next: Tab) => {
    setTab(next);
    const params = new URLSearchParams(searchParams.toString());
    params.set("tab", next);
    router.replace(`/manage?${params.toString()}`, { scroll: false });
  }, [router, searchParams]);

  useEffect(() => {
    if (permissions.length === 0) return;
    if (!visibleTabs.some((t) => t.id === tab) && visibleTabs.length > 0) {
      selectTab(visibleTabs[0].id);
    }
  }, [permissions.length, visibleTabs, tab, selectTab]);

  async function run(action: () => Promise<unknown>, success: string, fallback: string) {
    setBusy(true);
    setError(null);
    try {
      await action();
      toast.success(success);
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, fallback));
    } finally {
      setBusy(false);
    }
  }

  const field = (form: FormData, key: string) => String(form.get(key) ?? "").trim();

  // ── Clinic identity ──
  function saveClinic(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!clinic) return;
    const form = new FormData(event.currentTarget);
    void run(() => patch("/api/v1/clinic", {
      expected_version: clinic.version,
      name: field(form, "name"),
      address_line: field(form, "address_line") || null,
      phone: field(form, "phone") || null,
      email: field(form, "email") || null,
    }), "Clinic profile saved.", "The clinic profile could not be saved.");
  }

  async function uploadLogo(file: File) {
    if (!clinic) return;
    setBusy(true);
    setError(null);
    try {
      const media = await api<{ id: string }>("/api/v1/websites/media/upload", {
        method: "POST",
        headers: { "Content-Type": file.type, "X-CSRF-Token": csrfToken(), "X-Original-Filename": encodeURIComponent(file.name), "X-Alt-Text": "Clinic logo" },
        body: file,
      });
      await api("/api/v1/clinic", { method: "PATCH", headers: writeHeaders(), body: JSON.stringify({ expected_version: clinic.version, logo_media_id: media.id }) });
      toast.success("Clinic logo updated.");
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "The clinic logo could not be uploaded."));
    } finally {
      setBusy(false);
    }
  }

  const filteredServices = useMemo(() => {
    let result = services;
    if (serviceFilter !== "all") {
      result = result.filter((s) => (s.category ?? "General").toLowerCase() === serviceFilter.toLowerCase());
    }
    if (serviceSearch) {
      const q = serviceSearch.toLowerCase();
      result = result.filter((s) => s.name.toLowerCase().includes(q) || (s.category ?? "").toLowerCase().includes(q));
    }
    return result;
  }, [services, serviceFilter, serviceSearch]);

  const categories = useMemo(() => {
    const cats = new Set(services.map((s) => s.category ?? "General"));
    return Array.from(cats).sort();
  }, [services]);

  // ── Service CRUD ──

  function handleServiceSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const mode = field(form, "price_mode");
    const amount = Math.round(Number(field(form, "amount")) * 100);
    const body: Record<string, unknown> = {
      name: field(form, "name"),
      category: field(form, "category") || null,
      short_description: field(form, "short_description") || null,
      duration_minutes: Number(field(form, "duration")),
      buffer_before_minutes: Number(field(form, "buffer_before") || 0),
      buffer_after_minutes: Number(field(form, "buffer_after") || 0),
      price_mode: mode,
      amount_minor: mode === "contact" ? null : amount,
      currency: mode === "contact" ? null : clinicCurrency,
      approval_mode: field(form, "approval_mode"),
      visibility: field(form, "visibility"),
    };

    if (editService) {
      void run(
        () => patch(`/api/v1/services/${editService.id}`, { expected_version: editService.version, ...body }),
        "Service updated.", "The service could not be updated."
      ).then(() => { setEditService(null); setServiceDrawer(false); });
    } else {
      void run(
        () => post("/api/v1/services", body),
        "Service added.", "The service could not be created."
      ).then(() => setServiceDrawer(false));
    }
  }

  function duplicateService(service: Service) {
    void run(
      () => post("/api/v1/services", {
        name: `${service.name} (copy)`, category: service.category, short_description: service.short_description,
        duration_minutes: service.duration_minutes, buffer_before_minutes: service.buffer_before_minutes,
        buffer_after_minutes: service.buffer_after_minutes, price_mode: service.price_mode,
        amount_minor: service.amount_minor, currency: service.currency, approval_mode: service.approval_mode,
        visibility: service.visibility,
      }),
      "Service duplicated.", "The service could not be duplicated."
    );
  }

  async function toggleServiceStatus(service: Service) {
    const newStatus = service.status === "active" ? "archived" : "active";
    const ok = await confirm({ message: `${newStatus === "archived" ? "Deactivate" : "Reactivate"} "${service.name}"?`, danger: newStatus === "archived" });
    if (!ok) return;
    void run(
      () => post(`/api/v1/services/${service.id}/status`, { status: newStatus }),
      `Service ${newStatus === "archived" ? "deactivated" : "reactivated"}.`,
      "The status could not be changed."
    );
  }

  function importTemplate(template: ServiceTemplate) {
    void run(
      () => post("/api/v1/services/from-template", { template_id: template.id }),
      `"${template.name}" imported.`, "The template could not be imported."
    ).then(() => setImportDrawer(false));
  }

  // ── Staff ──

  function showInviteLink(link: InvitationLink) {
    setCopyState("idle");
    setInviteLink(link);
  }

  function closeInviteLink() {
    // The raw setup token must not outlive the dialog that displayed it.
    setInviteLink(null);
    setCopyState("idle");
  }

  async function copyInviteLink() {
    const url = inviteLink?.setup_url;
    if (!url) return;
    try {
      if (!window.isSecureContext || !navigator.clipboard?.writeText) throw new Error("Clipboard unavailable");
      await navigator.clipboard.writeText(url);
      setCopyState("copied");
    } catch {
      // Keep the link on screen and pre-select it so it can still be copied by hand.
      setCopyState("failed");
      inviteLinkInput.current?.focus();
      inviteLinkInput.current?.select();
    }
  }

  async function handleInvite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inviting) return;
    const form = new FormData(event.currentTarget);
    setInviting(true); setError(null);
    try {
      const result = await post<{ setup_url: string; email: string; role_name: string }>("/api/v1/staff/invitations", { email: field(form, "email"), role_name: inviteRole });
      if (!result?.setup_url) throw new Error("The server did not return a setup link. Please try again.");
      setStaffDrawer(false);
      showInviteLink({ setup_url: result.setup_url, email: result.email, role_name: result.role_name });
      toast.success("Invitation created. Copy the setup link to share it.");
      await load();
    } catch (reason) {
      // Leave the form open so the address and role are not lost on failure.
      toast.error(errorMessage(reason, "The invitation could not be created."));
    } finally { setInviting(false); }
  }

  async function reissueInvitation(inv: Invitation) {
    const ok = await confirm({ message: `Create a fresh setup link for ${inv.email}? The previous link stops working.`, confirmLabel: "New link" });
    if (!ok) return;
    setBusy(true);
    try {
      const result = await post<{ setup_url: string; email: string; role_name: string }>(`/api/v1/staff/invitations/${inv.id}/reissue`);
      if (!result?.setup_url) throw new Error("The server did not return a setup link. Please try again.");
      showInviteLink({ setup_url: result.setup_url, email: result.email, role_name: result.role_name });
      toast.success("New invitation link created.");
      await load();
    } catch (reason) {
      toast.error(errorMessage(reason, "A new link could not be created."));
    } finally { setBusy(false); }
  }

  async function revokeInvitation(invitationId: string) {
    const ok = await confirm({ message: "Cancel this invitation? The invite link will stop working.", danger: true });
    if (!ok) return;
    void run(
      () => api(`/api/v1/staff/invitations/${invitationId}`, { method: "DELETE", headers: writeHeaders() }),
      "Invitation cancelled.", "The invitation could not be cancelled."
    );
  }

  async function deleteInvitation(invitationId: string) {
    const ok = await confirm({ message: "Delete this invitation from the list? This cannot be undone.", danger: true });
    if (!ok) return;
    void run(
      () => api(`/api/v1/staff/invitations/${invitationId}/permanent`, { method: "DELETE", headers: writeHeaders() }),
      "Invitation deleted.", "The invitation could not be deleted."
    );
  }

  async function loadStaffDetail(user: StaffUser) {
    try {
      const [userRoles, userScopes] = await Promise.all([
        api<{ id: string; name: string }[]>(`/api/v1/staff/users/${user.id}/roles`),
        api<{ id: string; name: string }[]>(`/api/v1/staff/users/${user.id}/branch-scopes`),
      ]);
      setStaffDetail({ ...user, roles: userRoles ?? [], branch_scopes: userScopes ?? [] });
    } catch {
      setStaffDetail({ ...user, roles: [], branch_scopes: [] });
    }
  }

  async function saveRoles(userId: string, roleIds: string[]) {
    const isSelf = userId === currentUserId;
    if (isSelf) {
      const ok = await confirm({ message: "Changing your own roles signs you out so the new access takes effect. Continue?", danger: true });
      if (!ok) return;
    }
    setBusy(true);
    setError(null);
    try {
      await api(`/api/v1/staff/users/${userId}/roles`, {
        method: "PUT",
        headers: writeHeaders(),
        body: JSON.stringify({ role_ids: roleIds }),
      });
      if (isSelf) {
        toast.success("Roles updated. Sign in again with your new access.");
        window.location.assign("/login");
        return;
      }
      toast.success("Roles updated.");
      if (staffDetail) await loadStaffDetail(staffDetail);
    } catch (reason) {
      toast.error(errorMessage(reason, "The roles could not be updated."));
    } finally {
      setBusy(false);
    }
  }

  async function assignBranchScope(userId: string, branchId: string) {
    await run(
      () => post(`/api/v1/staff/users/${userId}/branch-scopes`, { branch_id: branchId }),
      "Branch scope assigned.", "The scope could not be assigned."
    );
    if (staffDetail) void loadStaffDetail(staffDetail);
  }

  async function removeBranchScope(userId: string, branchId: string) {
    await run(
      () => api(`/api/v1/staff/users/${userId}/branch-scopes/${branchId}`, { method: "DELETE", headers: writeHeaders() }),
      "Branch scope removed.", "The scope could not be removed."
    );
    if (staffDetail) void loadStaffDetail(staffDetail);
  }

  async function resetStaffPassword(user: StaffUser) {
    const ok = await confirm({ message: `Send a password reset for ${user.display_name}?` });
    if (!ok) return;
    void run(
      () => post(`/api/v1/staff/users/${user.id}/manual-reset`, { reason: "Admin-initiated reset" }),
      "Reset link sent.", "The reset could not be triggered."
    );
  }

  async function removeStaff(user: StaffUser) {
    const ok = await confirm({
      title: `Remove ${user.display_name}?`,
      message: `${user.display_name} (${user.normalized_email}) will be signed out, lose access to the clinic and be hidden from the active staff list. Their past appointments, clinical records and audit history are kept. You can restore them later from Removed staff.`,
      danger: true,
      confirmLabel: "Remove",
    });
    if (!ok) return;
    void run(
      () => post(`/api/v1/staff/users/${user.id}/archive`, { expected_version: user.version }),
      `${user.display_name} was removed from the staff list.`, "The staff member could not be removed."
    );
  }

  async function restoreStaff(user: StaffUser) {
    const ok = await confirm({
      message: `Restore ${user.display_name} to the staff list? They come back deactivated with their previous roles; use Reactivate when they should sign in again.`,
      confirmLabel: "Restore",
    });
    if (!ok) return;
    void run(
      () => post(`/api/v1/staff/users/${user.id}/restore`, { expected_version: user.version }),
      `${user.display_name} was restored as deactivated. Reactivate them to give back access.`, "The staff member could not be restored."
    );
  }

  async function deleteStaff(user: StaffUser) {
    const ok = await confirm({
      message: `Permanently delete ${user.display_name} (${user.normalized_email})? They lose their login for good and leave this list. This cannot be undone. Any appointments, invoices or notes they made are kept and still show their name.`,
      danger: true,
      confirmLabel: "Delete permanently",
    });
    if (!ok) return;
    void run(
      () => api(`/api/v1/staff/users/${user.id}?expected_version=${user.version}`, { method: "DELETE", headers: writeHeaders() }),
      `${user.display_name} was deleted.`, "The staff member could not be deleted."
    );
  }

  function requestAccess(code: string) {
    void run(() => post("/api/v1/upgrade-requests", { kind: "specialty", target_code: code }), "Request sent to the platform team.", "The request could not be sent.");
  }

  // ── Access requests ──

  function handleApprove(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!approveReq) return;
    const form = new FormData(event.currentTarget);
    const roleName = field(form, "role_name");
    const requested = approveReq;
    setBusy(true); setError(null);
    post<{ setup_url: string }>(`/api/v1/staff/access-requests/${requested.id}/approve`, { expected_version: requested.version, role_name: roleName })
      .then(async (result) => {
        const url = result?.setup_url ?? "";
        setApproveReq(null);
        if (url) {
          showInviteLink({ setup_url: url, email: requested.email, role_name: roleName });
          toast.success("Access approved. Copy the setup link to share it.");
        } else {
          toast.error("Access was approved but no setup link came back. Issue a new link from the invitations list.");
        }
        await load();
      })
      .catch((reason) => { toast.error(errorMessage(reason, "The request could not be approved.")); })
      .finally(() => { setBusy(false); });
  }

  async function rejectAccessRequest(req: AccessRequest) {
    const ok = await confirm({ message: `Reject the access request from ${req.email}? They will not be notified of the reason.`, danger: true, confirmLabel: "Reject" });
    if (!ok) return;
    void run(
      () => post(`/api/v1/staff/access-requests/${req.id}/reject`, { expected_version: req.version }),
      "Request rejected.", "The request could not be rejected."
    );
  }


  // ── Render ──
  return <main className="workspace-page manage-page">
    <div className="workspace-page-header">
      <div><p className="eyebrow">MANAGEMENT</p><h1>Run the clinic, <em>your way.</em></h1><p className="workspace-page-intro">Services, staff and access in one place.</p></div>
      <div className="header-actions"><button className="button button-secondary" onClick={() => void load()} disabled={loading}>Refresh <span>↻</span></button></div>
    </div>
    {error && <div className="workspace-alert" role="alert"><strong>{error}</strong><button className="ghost-button" onClick={() => void load()}>Try again <span>→</span></button></div>}

    <div className="pipeline-toolbar"><div className="pipeline-tabs" role="tablist">{visibleTabs.map((item) => <button key={item.id} role="tab" aria-selected={tab === item.id} className={tab === item.id ? "active" : ""} onClick={() => selectTab(item.id)}>{item.label}</button>)}</div></div>

    {/* ═══ CLINIC TAB ═══ */}
    {tab === "clinic" && <section className="surface-card">
      <div className="surface-card-heading"><div><p className="eyebrow">CLINIC IDENTITY</p><h2>Your name on every document.</h2></div></div>
      {clinic ? <div className="manage-clinic-grid">
        <div className="manage-clinic-logo">
          {clinic.logo_media_id
            ? <img src="/api/v1/clinic/logo" alt="Clinic logo" className="manage-clinic-logo-img" />
            : <div className="manage-clinic-logo-empty">No logo yet</div>}
          {can("website.edit") && <label className="button button-secondary manage-clinic-upload">
            {busy ? "Uploading…" : "Upload logo"}
            <input type="file" accept="image/png,image/jpeg,image/webp" hidden disabled={busy} onChange={(e) => { const file = e.target.files?.[0]; if (file) void uploadLogo(file); e.target.value = ""; }} />
          </label>}
          {!can("website.edit") && <p className="manage-clinic-hint">Ask someone with website access to upload the logo.</p>}
        </div>
        <form className="drawer-form manage-clinic-form" onSubmit={saveClinic}>
          <label>Clinic name<input name="name" defaultValue={clinic.name} required maxLength={200} disabled={!can("clinic.update")} /></label>
          <label>Address<textarea name="address_line" defaultValue={clinic.address_line ?? ""} rows={2} maxLength={300} disabled={!can("clinic.update")} /></label>
          <label>Phone<input name="phone" defaultValue={clinic.phone ?? ""} maxLength={40} disabled={!can("clinic.update")} /></label>
          <label>Email<input name="email" type="email" defaultValue={clinic.email ?? ""} maxLength={320} disabled={!can("clinic.update")} /></label>
          <p className="manage-clinic-hint">This name, address and phone print on encounter summaries and appear on your public forms.</p>
          {can("clinic.update") && <button className="button button-primary" type="submit" disabled={busy}>{busy ? "Saving…" : "Save profile"} <span>→</span></button>}
        </form>
      </div> : <div className="dashboard-empty"><strong>Clinic profile unavailable</strong><span>You need clinic.read access to view it.</span></div>}
    </section>}

    {/* ═══ SERVICES TAB ═══ */}
    {tab === "services" && <section className="surface-card">
      <div className="surface-card-heading">
        <div><p className="eyebrow">SERVICE CATALOG</p><h2>What patients can book.</h2></div>
        <div className="header-actions">
          {can("service.manage") && <button className="button button-secondary" onClick={() => setImportDrawer(true)}>Import from catalog</button>}
          {can("service.manage") && <button className="button button-primary" onClick={() => { setEditService(null); setServiceDrawer(true); }}>Add service <span>＋</span></button>}
        </div>
      </div>

      <div className="manage-page-filter">
        <input type="search" className="manage-page-filter-search" placeholder="Search services…" value={serviceSearch} onChange={(e) => setServiceSearch(e.target.value)} />
        <div className="pipeline-tabs" role="tablist">
          <button role="tab" aria-selected={serviceFilter === "all"} className={serviceFilter === "all" ? "active" : ""} onClick={() => setServiceFilter("all")}>All ({services.length})</button>
          {categories.map((cat) => <button key={cat} role="tab" aria-selected={serviceFilter === cat} className={serviceFilter === cat ? "active" : ""} onClick={() => setServiceFilter(cat)}>{cat} ({services.filter((s) => (s.category ?? "General") === cat).length})</button>)}
        </div>
      </div>

      <div className="invoice-list">
        {!loading && filteredServices.length === 0 && <div className="dashboard-empty"><strong>{serviceSearch || serviceFilter !== "all" ? "No matching services" : "No services yet"}</strong><span>Add one or import from the master catalog.</span></div>}
        {filteredServices.map((item) => <article className="invoice-row" key={item.id}>
          <div className="invoice-mark">{item.name.slice(0, 2).toUpperCase()}</div>
          <div className="invoice-main">
            <h3>{item.name}</h3>
            <p>{item.category ?? "General"} · {item.duration_minutes} min{item.buffer_before_minutes || item.buffer_after_minutes ? ` (${item.buffer_before_minutes}+${item.buffer_after_minutes} buffer)` : ""} · {item.price_mode === "contact" || item.amount_minor == null ? "Contact for price" : money(item.amount_minor, item.currency ?? clinicCurrency)}</p>
            {item.short_description && <small className="manage-page-service-desc">{item.short_description}</small>}
          </div>
          <div className="invoice-actions">
            <span className={`pipeline-status status-${item.status === "active" ? "paid" : "void"}`}>{item.status}</span>
            <span className={`pipeline-status status-${item.visibility === "public" ? "contacted" : "void"} manage-page-visibility`}>{item.visibility}</span>
            {can("service.manage") && <>
              <button className="text-control" disabled={busy} onClick={() => { setEditService(item); setServiceDrawer(true); }}>Edit</button>
              <button className="text-control" disabled={busy} onClick={() => duplicateService(item)}>Duplicate</button>
              <button className="text-control" disabled={busy} onClick={() => void run(() => patch(`/api/v1/services/${item.id}`, { expected_version: item.version, visibility: item.visibility === "public" ? "hidden" : "public" }), "Visibility updated.", "The service could not be updated.")}>{item.visibility === "public" ? "Hide" : "Show"}</button>
              <button className="text-control" disabled={busy} onClick={() => void toggleServiceStatus(item)}>{item.status === "active" ? "Deactivate" : "Reactivate"}</button>
            </>}
          </div>
        </article>)}
      </div>
    </section>}

    {/* ═══ STAFF TAB ═══ */}
    {tab === "staff" && <section className="surface-card">
      <div className="surface-card-heading"><div><p className="eyebrow">TEAM</p><h2>Invite, don&#39;t share logins.</h2></div>{can("staff.manage") && <button className="button button-primary" onClick={() => setStaffDrawer(true)}>Invite staff <span>＋</span></button>}</div>

      {invitations.length > 0 && <div className="manage-page-pending-invites">
        <p className="eyebrow manage-page-invites-head">INVITATIONS</p>
        <div className="invoice-list">
          {invitations.map((inv) => <article className="invoice-row" key={inv.id}>
            <div className="invoice-mark manage-page-invite-mark">✉</div>
            <div className="invoice-main">
              <h3>{inv.email}</h3>
              <small>
                {inv.role_name ? `${label(inv.role_name)} · ` : ""}Invited {new Date(inv.created_at).toLocaleDateString()}
                {inv.status === "pending" && inv.expires_at ? ` · expires ${new Date(inv.expires_at).toLocaleString()}` : ""}
              </small>
            </div>
            <div className="invoice-actions">
              <span className={`pipeline-status status-${INVITE_STATUS_TONE[inv.status] ?? "void"}`}>{label(inv.status)}</span>
              {can("staff.manage") && (inv.status === "pending" || inv.status === "expired") && <button className="text-control" disabled={busy} onClick={() => void reissueInvitation(inv)}>New link</button>}
              {can("staff.manage") && inv.status === "pending" && <button className="text-control" disabled={busy} onClick={() => void revokeInvitation(inv.id)}>Cancel</button>}
              {can("staff.manage") && (inv.status === "revoked" || inv.status === "expired") && <button className="text-control" disabled={busy} onClick={() => void deleteInvitation(inv.id)}>Delete</button>}
            </div>
          </article>)}
        </div>
      </div>}

      <div className="invoice-list">
        {!loading && staff.length === 0 && <div className="dashboard-empty"><strong>No staff yet</strong><span>Invited team members appear here once they accept.</span></div>}
        {staff.map((item) => <article className="invoice-row" key={item.id}>
          <div className="invoice-mark">{item.display_name.slice(0, 2).toUpperCase()}</div>
          <div className="invoice-main">
            <h3>{item.display_name}</h3>
            <p>{item.normalized_email}</p>
            <small>{item.last_login_at ? `Last sign-in ${new Date(item.last_login_at).toLocaleDateString()}` : "Never signed in"}</small>
          </div>
          <div className="invoice-actions">
            <span className={`pipeline-status status-${item.status === "active" ? "paid" : "void"}`}>{item.status}</span>
            {can("staff.manage") && <>
              <button className="text-control" disabled={busy} onClick={() => void loadStaffDetail(item)}>Manage</button>
              <button className="text-control" disabled={busy} onClick={() => void run(() => post(`/api/v1/staff/users/${item.id}/status`, { expected_version: item.version, status: item.status === "active" ? "suspended" : "active" }), "Staff status updated.", "The status could not be changed.")}>{item.status === "active" ? "Suspend" : "Reactivate"}</button>
              {item.id !== currentUserId && <button className="text-control" disabled={busy} onClick={() => void removeStaff(item)}>Remove</button>}
            </>}
          </div>
        </article>)}
      </div>

      {removedStaff.length > 0 && <div className="manage-page-pending-invites">
        <p className="eyebrow manage-page-invites-head">REMOVED STAFF</p>
        <div className="invoice-list">
          {removedStaff.map((item) => <article className="invoice-row" key={item.id}>
            <div className="invoice-mark">{item.display_name.slice(0, 2).toUpperCase()}</div>
            <div className="invoice-main">
              <h3>{item.display_name}</h3>
              <p>{item.normalized_email}</p>
              {item.archived_at && <small>Removed {new Date(item.archived_at).toLocaleDateString()}</small>}
            </div>
            <div className="invoice-actions">
              <span className="pipeline-status status-void">removed</span>
              {can("staff.manage") && <button className="text-control" disabled={busy} onClick={() => void restoreStaff(item)}>Restore</button>}
              {can("staff.manage") && <button className="text-control" disabled={busy} onClick={() => void deleteStaff(item)}>Delete</button>}
            </div>
          </article>)}
        </div>
      </div>}
    </section>}

    {/* ═══ ACCESS REQUESTS TAB ═══ */}
    {tab === "access-requests" && <section className="surface-card">
      <div className="surface-card-heading"><div><p className="eyebrow">ACCESS REQUESTS</p><h2>You decide who gets in.</h2></div></div>
      <div className="invoice-list">
        {!loading && accessRequests.length === 0 && <div className="dashboard-empty"><strong>No pending requests</strong><span>Access requests submitted for your clinic appear here for review. Nobody gets in without your approval.</span></div>}
        {accessRequests.map((req) => <article className="invoice-row" key={req.id}>
          <div className="invoice-mark">{(req.display_name ?? req.email).slice(0, 2).toUpperCase()}</div>
          <div className="invoice-main">
            <h3>{req.display_name ?? req.email}</h3>
            <p>{req.email}{req.requested_role ? ` · requested: ${req.requested_role}` : ""}</p>
            {req.reason && <small className="manage-page-service-desc">{req.reason}</small>}
            <small>Requested {new Date(req.created_at).toLocaleDateString()}</small>
          </div>
          <div className="invoice-actions">
            <span className="pipeline-status status-contacted">Pending</span>
            {can("staff.manage") && <>
              <button className="text-control" disabled={busy} onClick={() => setApproveReq(req)}>Approve</button>
              <button className="text-control" disabled={busy} onClick={() => void rejectAccessRequest(req)}>Reject</button>
            </>}
          </div>
        </article>)}
      </div>
    </section>}

    {/* ═══ ROLES TAB ═══ */}
    {tab === "roles" && <section className="surface-card">
      <div className="surface-card-heading"><div><p className="eyebrow">ACCESS CONTROL</p><h2>What each role can do.</h2></div>
        {can("staff.manage") && <button className="button button-primary" onClick={() => { setEditRole(null); setRoleDrawer(true); }}>Create role <span>＋</span></button>}
      </div>
      <div className="invoice-list">{roles.map((role) => <article className="invoice-row manage-page-role-row" key={role.id} role="button" tabIndex={0} aria-expanded={roleDetail?.id === role.id} onClick={() => setRoleDetail(roleDetail?.id === role.id ? null : role)} onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setRoleDetail(roleDetail?.id === role.id ? null : role); } }}>
        <div className="invoice-mark">{role.name.slice(0, 2).toUpperCase()}</div>
        <div className="invoice-main">
          <h3>{label(role.name)}<span className={`manage-page-role-label${role.is_system ? "" : " is-custom"}`}>{role.is_system ? (role.customized ? "System role · customised" : "System role") : "Custom"}</span></h3>
          <p>{role.permissions.length} permissions</p>
          {roleDetail?.id === role.id && <div className="manage-page-role-detail">
            <p className="eyebrow">PERMISSIONS</p>
            <div className="manage-page-role-badges">
              {role.permissions.map((p) => <span key={p.code} className="tag-pill manage-page-role-perm-tag">{p.code}</span>)}
            </div>
            {role.name === "owner" && <p className="drawer-note">The owner role always has full access, so it cannot be edited.</p>}
            {can("staff.manage") && role.name !== "owner" && <div className="manage-page-role-actions">
              <button className="button button-secondary" disabled={busy} onClick={(e) => { e.stopPropagation(); setEditRole(role); setRoleDrawer(true); }}>Edit permissions</button>
              {(!role.is_system || role.customized) && <button className="button button-danger" disabled={busy} onClick={(e) => { e.stopPropagation(); void (async () => {
                const ok = await confirm(role.customized
                  ? { message: `Reset "${label(role.name)}" to the default permissions? Staff with this role keep it.`, danger: true, confirmLabel: "Reset role" }
                  : { message: `Delete the "${label(role.name)}" role? Staff who have it will lose it. This cannot be undone.`, danger: true, confirmLabel: "Delete role" });
                if (!ok) return;
                void run(
                  () => api(`/api/v1/staff/roles/${role.id}`, { method: "DELETE", headers: writeHeaders() }),
                  role.customized ? "Role reset to default." : "Role deleted.", role.customized ? "The role could not be reset." : "The role could not be deleted."
                );
                setRoleDetail(null);
              })(); }}>{role.customized ? "Reset to default" : "Delete"}</button>}
            </div>}
          </div>}
        </div>
      </article>)}</div>
    </section>}

    {/* ═══ MODULES TAB ═══ */}
    {tab === "modules" && <section className="surface-card">
      <div className="surface-card-heading"><div><p className="eyebrow">SPECIALTIES &amp; PLAN</p><h2>Grow without migrating.</h2></div></div>

      {subscription && <div className="manage-page-plan-card">
        <div>
          <p className="eyebrow">CURRENT PLAN</p>
          <strong>{subscription.name}</strong>
          <span className={`pipeline-status ${subscription.status === "active" ? "status-paid" : subscription.status === "cancelled" ? "status-void" : "status-contacted"} manage-page-plan-status`}>{label(subscription.status)}</span>
          {subscription.ends_at && <small className="manage-page-plan-end">Ends {new Date(subscription.ends_at).toLocaleDateString()}</small>}
        </div>
        {subscription.status === "active" && can("admin.plan.manage") && <button className="button button-danger" disabled={busy} onClick={() => void (async () => {
          const ok = await confirm({ title: "Cancel subscription", message: "Your clinic will lose access to premium features when the current billing period ends. This cannot be undone from the dashboard — contact support to reactivate.", danger: true, confirmLabel: "Cancel plan" });
          if (!ok) return;
          setBusy(true);
          try {
            await api("/api/v1/governance/subscription", { method: "PUT", headers: writeHeaders(), body: JSON.stringify({ plan_code: subscription.code, status: "cancelled" }) });
            toast.success("Subscription cancelled. Access continues until the end of the current period.");
            await load();
          } catch (reason) { toast.error(errorMessage(reason, "The subscription could not be cancelled.")); }
          finally { setBusy(false); }
        })()}>Cancel plan</button>}
      </div>}

      {featureLimits.length > 0 && <>
        <p className="eyebrow manage-page-usage-head">PLAN USAGE</p>
        <div className="manage-page-usage-grid">
          {featureLimits.map((fl) => {
            const pct = fl.limit_value > 0 ? Math.min(100, Math.round((fl.current_usage / fl.limit_value) * 100)) : 0;
            const tone = pct > 90 ? "is-danger" : pct > 70 ? "is-warn" : "";
            return <div key={fl.feature} className="manage-page-usage-card">
              <div className="manage-page-usage-top"><strong>{label(fl.feature)}</strong><span className="manage-page-usage-count">{fl.current_usage}/{fl.limit_value}</span></div>
              <div className={`manage-page-usage-bar ${tone}`.trim()}><span style={{ width: `${pct}%` }} /></div>
            </div>;
          })}
        </div>
      </>}

      <div className="surface-card-heading manage-subhead"><div><p className="eyebrow">SPECIALTY LIBRARY</p></div></div>
      <div className="invoice-list">
        {specialties.map((item) => <article className="invoice-row" key={item.id}>
          <div className="invoice-mark">{item.code.slice(0, 3).toUpperCase()}</div>
          <div className="invoice-main"><h3>{item.name}</h3><p>{item.description}</p></div>
          <div className="invoice-actions">
            {item.enabled
              ? <span className="pipeline-status status-paid">Enabled</span>
              : upgrades.some((r) => r.kind === "specialty" && r.target_code === item.code && r.status === "pending")
                ? <span className="pipeline-status status-contacted">Request pending</span>
                : can("clinic.update") ? <button className="button button-secondary" disabled={busy} onClick={() => requestAccess(item.code)}>Request access</button>
                  : <span className="pipeline-status status-void">Locked</span>}
          </div>
        </article>)}
      </div>

      {upgrades.length > 0 && <>
        <div className="surface-card-heading manage-subhead"><div><p className="eyebrow">REQUEST HISTORY</p></div></div>
        <div className="invoice-list">{upgrades.map((item) => <article className="invoice-row" key={item.id}>
          <div className="invoice-mark">↑</div>
          <div className="invoice-main">
            <h3>{label(item.kind)} · {item.target_code}</h3>
            <p>{item.decision_note ?? item.message ?? "Awaiting review"}</p>
            <small>{new Date(item.created_at).toLocaleString()}</small>
          </div>
          <div className="invoice-actions">
            <span className={`pipeline-status status-${item.status === "approved" ? "paid" : item.status === "pending" ? "contacted" : "void"}`}>{item.status}</span>
            {item.status === "pending" && can("clinic.update") && <button className="text-control" disabled={busy} onClick={() => void run(() => post(`/api/v1/upgrade-requests/${item.id}/cancel`), "Request cancelled.", "The request could not be cancelled.")}>Cancel</button>}
          </div>
        </article>)}</div>
      </>}
    </section>}

    {/* ═══ SERVICE DRAWER ═══ */}
    <Drawer open={serviceDrawer} onClose={() => { setServiceDrawer(false); setEditService(null); }} title={editService ? "Edit service" : "Add service"} subtitle="SERVICE CATALOG">
      <form className="drawer-form" id="service-form" onSubmit={handleServiceSubmit}>
        <label>Service name
          <span className="drawer-note">required</span>
          <input name="name" required maxLength={160} placeholder="e.g. HydraFacial, Teeth Cleaning" defaultValue={editService?.name ?? ""} key={editService?.id ?? "new"} />
        </label>
        <div className="drawer-form-row drawer-form-row-2">
          <label>Category
            <span className="drawer-note">optional</span>
            <select name="category" defaultValue={editService?.category ?? ""} key={`cat-${editService?.id ?? "new"}`}>
              <option value="">None</option>
              {SERVICE_CATEGORIES.map((c) => <option key={c} value={c}>{c}</option>)}
            </select>
          </label>
          <label>Duration (min)<input name="duration" type="number" min={5} max={1440} defaultValue={editService?.duration_minutes ?? 30} required key={`dur-${editService?.id ?? "new"}`} /></label>
        </div>
        <label>Short description
          <span className="drawer-note">optional</span>
          <input name="short_description" maxLength={500} placeholder="Brief description for listings" defaultValue={editService?.short_description ?? ""} key={`desc-${editService?.id ?? "new"}`} />
        </label>
        <p className="drawer-form-section-label">SCHEDULING</p>
        <div className="drawer-form-row drawer-form-row-2">
          <label>Buffer before (min)<input name="buffer_before" type="number" min={0} max={240} defaultValue={editService?.buffer_before_minutes ?? 0} key={`bb-${editService?.id ?? "new"}`} /></label>
          <label>Buffer after (min)<input name="buffer_after" type="number" min={0} max={240} defaultValue={editService?.buffer_after_minutes ?? 0} key={`ba-${editService?.id ?? "new"}`} /></label>
        </div>
        <p className="drawer-form-section-label">PRICING</p>
        <div className="drawer-form-row drawer-form-row-2">
          <label>Pricing model<select name="price_mode" defaultValue={editService?.price_mode ?? "exact"} key={`pm-${editService?.id ?? "new"}`}><option value="exact">Exact price</option><option value="starting_at">Starting at</option><option value="range">Range</option><option value="contact">Contact for price</option></select></label>
          <label>Price ({clinicCurrency})<input name="amount" type="number" min={0} step="0.01" defaultValue={editService?.amount_minor != null ? editService.amount_minor / 100 : 0} key={`amt-${editService?.id ?? "new"}`} /></label>
        </div>
        <p className="drawer-form-section-label">BOOKING &amp; VISIBILITY</p>
        <div className="drawer-form-row drawer-form-row-2">
          <label>Approval<select name="approval_mode" defaultValue={editService?.approval_mode ?? "staff_approval"} key={`ap-${editService?.id ?? "new"}`}><option value="instant">Instant booking</option><option value="staff_approval">Staff approval</option></select></label>
          <label>Website visibility<select name="visibility" defaultValue={editService?.visibility ?? "public"} key={`vis-${editService?.id ?? "new"}`}><option value="public">Visible</option><option value="hidden">Hidden</option></select></label>
        </div>
        <button className="button button-primary" type="submit" disabled={busy}>{busy ? "Saving…" : editService ? "Update service" : "Save service"} <span>→</span></button>
      </form>
    </Drawer>

    {/* ═══ IMPORT DRAWER ═══ */}
    <Drawer open={importDrawer} onClose={() => setImportDrawer(false)} title="Import from master catalog" subtitle="SERVICE TEMPLATES">
      <div className="drawer-form">
        {templates.length === 0 && <p className="drawer-note">No templates available in the master catalog, or you&#39;ve imported them all.</p>}
        {templates.map((t) => <article className="invoice-row manage-page-role-row" key={t.id} role="button" tabIndex={0} onClick={() => importTemplate(t)} onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); importTemplate(t); } }}>
          <div className="invoice-mark">{t.name.slice(0, 2).toUpperCase()}</div>
          <div className="invoice-main">
            <h3>{t.name}</h3>
            <p>{t.category ?? "General"}{t.specialty_code ? ` · ${t.specialty_code}` : ""} · {t.duration_minutes} min{t.amount_minor != null ? ` · ${money(t.amount_minor, t.currency ?? clinicCurrency)}` : ""}</p>
          </div>
          <div className="invoice-actions"><button className="button button-secondary" disabled={busy}>Import</button></div>
        </article>)}
      </div>
    </Drawer>

    {/* ═══ STAFF INVITE DRAWER ═══ */}
    <Drawer open={staffDrawer} onClose={() => setStaffDrawer(false)} title="Invite staff member" subtitle="NEW INVITATION">
      <form className="drawer-form" id="invite-form" onSubmit={handleInvite}>
        <label>Email address
          <span className="drawer-note">required</span>
          <input name="email" type="email" required placeholder="doctor@clinic.com" />
        </label>
        <label>Role
          <select name="role_name" value={inviteRole} onChange={(e) => setInviteRole(e.target.value)}>
            {INVITABLE_ROLES.map((role) => <option key={role} value={role}>{label(role)}</option>)}
          </select>
        </label>
        <p className="drawer-note">A one-time setup link is generated and shown here so you can copy and share it. The owner role is assigned from the staff drawer after the member accepts.</p>
        <button className="button button-primary" type="submit" disabled={inviting}>{inviting ? "Creating…" : "Create invitation"} <span>→</span></button>
      </form>
    </Drawer>

    {/* ═══ INVITE LINK DIALOG ═══ */}
    <Drawer open={!!inviteLink} onClose={closeInviteLink} title="Invitation link ready" subtitle="SHARE SETUP LINK">
      {inviteLink && <div className="drawer-form">
        <p className="drawer-note"><strong>Invitation created</strong> — copy this setup link and send it to the team member.</p>
        <div className="staff-info">
          <p className="drawer-note">{inviteLink.email}</p>
          <p className="drawer-note">Role on acceptance: <strong>{label(inviteLink.role_name)}</strong></p>
        </div>
        <label>Setup link
          <input ref={inviteLinkInput} readOnly value={inviteLink.setup_url} onFocus={(e) => e.currentTarget.select()} onClick={(e) => e.currentTarget.select()} className="manage-page-invite-url" />
        </label>
        <button className="button button-primary" type="button" onClick={() => void copyInviteLink()}>Copy link</button>
        {copyState === "copied" && <p className="drawer-note" role="status">Link copied to clipboard.</p>}
        {copyState === "failed" && <p className="drawer-note" role="status">Couldn&#39;t copy automatically. The link is selected — press Ctrl+C (⌘C on Mac) to copy it.</p>}
        <p className="drawer-note">This link expires 24 hours after creation and works once. If it is lost, use “New link” on the invitation — the old link stops working.</p>
        <button className="button button-secondary" type="button" onClick={closeInviteLink}>Done</button>
      </div>}
    </Drawer>

    {/* ═══ APPROVE ACCESS REQUEST DRAWER ═══ */}
    <Drawer open={!!approveReq} onClose={() => setApproveReq(null)} title={approveReq ? `Approve ${approveReq.email}` : "Approve request"} subtitle="GRANT ACCESS">
      {approveReq && <form className="drawer-form" id="approve-form" onSubmit={handleApprove}>
        <p className="drawer-note">Choose the role this person will get. Approving generates a secure setup link that appears in the invitation dialog for you to copy and share; they set their own password when they accept. You can refine roles and branch scopes afterwards.</p>
        <label>Role
          <span className="drawer-note">required</span>
          <select name="role_name" required defaultValue="receptionist">
            {INVITABLE_ROLES.map((role) => <option key={role} value={role}>{label(role)}</option>)}
          </select>
        </label>
        {approveReq.reason && <p className="drawer-note">Reason given: {approveReq.reason}</p>}
        <button className="button button-primary" type="submit" disabled={busy}>{busy ? "Approving…" : "Approve & invite"} <span>→</span></button>
      </form>}
    </Drawer>

    {/* ═══ ROLE DRAWER ═══ */}
    <Drawer open={roleDrawer} onClose={() => { setRoleDrawer(false); setEditRole(null); }} title={editRole ? `Edit ${label(editRole.name)}` : "Create role"} subtitle="ACCESS CONTROL">
      <RoleEditor
        role={editRole}
        busy={busy}
        allPermissions={allPermissions}
        onSave={(name, perms) => {
          if (editRole) {
            const body: Record<string, unknown> = { permissions: perms };
            if (!editRole.is_system) body.name = name;
            void run(
              () => patch(`/api/v1/staff/roles/${editRole.id}`, body),
              "Role updated.", "The role could not be updated."
            ).then(() => { setRoleDrawer(false); setEditRole(null); setRoleDetail(null); });
          } else {
            void run(
              () => post("/api/v1/staff/roles", { name, permissions: perms }),
              "Role created.", "The role could not be created."
            ).then(() => { setRoleDrawer(false); setEditRole(null); });
          }
        }}
      />
    </Drawer>

    {/* ═══ STAFF DETAIL DRAWER ═══ */}
    <Drawer open={!!staffDetail} onClose={() => setStaffDetail(null)} title={staffDetail ? `Manage ${staffDetail.display_name}` : "Staff detail"} subtitle="TEAM MEMBER" width={520} className="staff-detail-drawer">
      {staffDetail && <div className="drawer-form staff-info">
        <div className="staff-detail-identity">
          <p className="drawer-note staff-detail-email">{staffDetail.normalized_email}</p>
          <span className={`pipeline-status status-${staffDetail.status === "active" ? "paid" : "void"}`}>{staffDetail.status}</span>
        </div>

        <div className="staff-detail-section">
          <p className="section-label">ASSIGNED ROLES</p>
          <StaffRolesForm
            key={`${staffDetail.id}:${(staffDetail.roles ?? []).map((r) => r.id).sort().join(",")}`}
            userRoles={(staffDetail.roles ?? []).map((r) => r.id)}
            roles={roles}
            canManage={can("staff.manage")}
            isSelf={!!currentUserId && staffDetail.id === currentUserId}
            busy={busy}
            onSave={(roleIds) => void saveRoles(staffDetail.id, roleIds)}
          />
        </div>

        <div className="staff-detail-section">
          <p className="section-label">BRANCH SCOPES</p>
          <p className="drawer-note">Restrict this user to specific branches. No scopes = access to all branches.</p>
          {(staffDetail.branch_scopes ?? []).length === 0
            ? <p className="drawer-note staff-branch-empty">All branches (no restrictions)</p>
            : <div className="manage-page-staff-tags">
              {(staffDetail.branch_scopes ?? []).map((b) => <span key={b.id} className="tag-pill">
                {b.name}
                {can("staff.manage") && <button className="tag-pill-remove" disabled={busy} onClick={(e) => { e.stopPropagation(); void removeBranchScope(staffDetail.id, b.id); }} title="Remove scope">×</button>}
              </span>)}
            </div>}
          {can("staff.manage") && <div className="manage-page-staff-add">
            <select onChange={(e) => { if (e.target.value) { void assignBranchScope(staffDetail.id, e.target.value); e.target.value = ""; } }}>
              <option value="">+ Add branch scope…</option>
              {branches.filter((b) => !(staffDetail.branch_scopes ?? []).some((bs) => bs.id === b.id)).map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}
            </select>
          </div>}
        </div>

        {can("staff.manage") && <button className="button button-secondary" type="button" disabled={busy} onClick={() => { if (staffDetail) void resetStaffPassword(staffDetail); }}>Reset password</button>}
      </div>}
    </Drawer>
  </main>;
}

function StaffRolesForm({ userRoles, roles, canManage, isSelf, busy, onSave }: {
  userRoles: string[];
  roles: Role[];
  canManage: boolean;
  isSelf: boolean;
  busy: boolean;
  onSave: (roleIds: string[]) => void;
}) {
  const [selected, setSelected] = useState<string[]>(userRoles);
  const dirty = selected.length !== userRoles.length || selected.some((id) => !userRoles.includes(id));
  const toggle = (id: string) =>
    setSelected((prev) => (prev.includes(id) ? prev.filter((value) => value !== id) : [...prev, id]));
  return <>
    <p className="drawer-note">Pick every role this person should have, then save. All changes apply together.</p>
    <div className="staff-role-list">
      {roles.map((role) => <label key={role.id} className="staff-role-option">
        <input type="checkbox" checked={selected.includes(role.id)} disabled={!canManage || busy} onChange={() => toggle(role.id)} />
        <span>{label(role.name)}</span>
        {role.is_system && <span className="staff-role-tag">system</span>}
      </label>)}
      {roles.length === 0 && <p className="drawer-note">No roles available.</p>}
    </div>
    {isSelf && <p className="drawer-note">This is your own account. Saving signs you out so the new access takes effect.</p>}
    {canManage && <button className="button button-primary" type="button" disabled={busy || !dirty} onClick={() => onSave(selected)}>
      {busy ? "Saving…" : "Save roles"}
    </button>}
  </>;
}

function RoleEditor({ role, allPermissions, busy, onSave }: {
  role: Role | null;
  allPermissions: { code: string; description: string }[];
  busy: boolean;
  onSave: (name: string, permissions: string[]) => void;
}) {
  const [name, setName] = useState(role?.name ?? "");
  const [selected, setSelected] = useState<Set<string>>(new Set(role?.permissions.map((p) => p.code) ?? []));
  const [search, setSearch] = useState("");

  const groups = useMemo(() => {
    const map = new Map<string, { code: string; description: string }[]>();
    for (const p of allPermissions) {
      const group = p.code.split(".")[0];
      if (!map.has(group)) map.set(group, []);
      map.get(group)!.push(p);
    }
    return Array.from(map.entries()).sort((a, b) => a[0].localeCompare(b[0]));
  }, [allPermissions]);

  const toggle = (code: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(code)) next.delete(code); else next.add(code);
      return next;
    });
  };

  const toggleGroup = (codes: string[]) => {
    const allOn = codes.every((c) => selected.has(c));
    setSelected((prev) => {
      const next = new Set(prev);
      for (const c of codes) { if (allOn) next.delete(c); else next.add(c); }
      return next;
    });
  };

  const filtered = search
    ? groups.map(([g, perms]) => [g, perms.filter((p) => p.code.includes(search.toLowerCase()) || p.description.toLowerCase().includes(search.toLowerCase()))] as [string, typeof perms]).filter(([, p]) => p.length > 0)
    : groups;

  return <form className="drawer-form" id="role-form" onSubmit={(e) => { e.preventDefault(); onSave(name.trim(), Array.from(selected).sort()); }}>
    {!(role?.is_system) && <label>Role name<input value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. Lab Technician" required /></label>}
    {role?.is_system && <div className="manage-page-invite-prompt"><p className="drawer-note">Built-in role — the name stays fixed, but you can change its permissions for this clinic.</p></div>}
    <div>
      <div className="role-editor-head">
        <p className="drawer-form-section-label">PERMISSIONS ({selected.size}/{allPermissions.length})</p>
        <div className="manage-page-role-actions">
          <button type="button" className="ghost-button" onClick={() => setSelected(new Set(allPermissions.map((p) => p.code)))}>Select all</button>
          <button type="button" className="ghost-button" onClick={() => setSelected(new Set())}>Clear all</button>
        </div>
      </div>
      <input type="search" className="role-editor-search" placeholder="Filter permissions…" value={search} onChange={(e) => setSearch(e.target.value)} />
      <div className="role-permissions">
        {filtered.map(([group, perms]) => (
          <div key={group}>
            <div className="perm-group-header" onClick={() => toggleGroup(perms.map((p) => p.code))}>
              <input type="checkbox" checked={perms.every((p) => selected.has(p.code))} readOnly />
              <strong>{group}</strong>
              <span>({perms.filter((p) => selected.has(p.code)).length}/{perms.length})</span>
            </div>
            {perms.map((p) => (
              <label key={p.code} className="perm-item">
                <input type="checkbox" checked={selected.has(p.code)} onChange={() => toggle(p.code)} />
                <span className="perm-code">{p.code}</span>
                <span className="perm-desc">{p.description}</span>
              </label>
            ))}
          </div>
        ))}
      </div>
    </div>
    <button className="button button-primary" type="submit" disabled={busy}>{busy ? "Saving…" : role ? "Update role" : "Create role"} <span>→</span></button>
  </form>;
}
