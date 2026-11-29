import { execFileSync } from "node:child_process";
import { expect, test, type Browser, type BrowserContext, type Locator, type Page } from "@playwright/test";

/**
 * Real-backend public signup / platform-admin approval journey.
 *
 * This spec is intentionally skipped unless an isolated environment is supplied:
 *   E2E_WEB_URL, E2E_ADMIN_EMAIL, E2E_ADMIN_PASSWORD, E2E_OWNER_A_EMAIL,
 *   E2E_OWNER_B_EMAIL, E2E_OWNER_PASSWORD, E2E_ACTIVATION_PASSWORD,
 *   E2E_ADMIN_DATABASE_URL (plain postgresql:// URL for psql assertions)
 *
 * The database name must start with carefully_signup_e2e_ so a normal local/CI
 * run can never point these tests at the production database by accident.
 */
const WEB_URL = process.env.E2E_WEB_URL ?? "http://127.0.0.1:3100";
const ADMIN_EMAIL = process.env.E2E_ADMIN_EMAIL ?? "";
const ADMIN_PASSWORD = process.env.E2E_ADMIN_PASSWORD ?? "";
const OWNER_A_EMAIL = process.env.E2E_OWNER_A_EMAIL ?? "";
const OWNER_B_EMAIL = process.env.E2E_OWNER_B_EMAIL ?? "";
const OWNER_PASSWORD = process.env.E2E_OWNER_PASSWORD ?? "";
const ACTIVATION_PASSWORD = process.env.E2E_ACTIVATION_PASSWORD ?? "";
const ADMIN_DB_URL = process.env.E2E_ADMIN_DATABASE_URL ?? "";
const DB_NAME = (() => {
  try { return ADMIN_DB_URL ? new URL(ADMIN_DB_URL).pathname.replace(/^\//, "") : ""; } catch { return ""; }
})();
const configured = Boolean(
  WEB_URL && ADMIN_EMAIL && ADMIN_PASSWORD && OWNER_A_EMAIL && OWNER_B_EMAIL &&
  OWNER_PASSWORD && ACTIVATION_PASSWORD && ADMIN_DB_URL && DB_NAME.startsWith("carefully_signup_e2e_"),
);

const q = (value: string) => value.replaceAll("'", "''");
const sqlText = (query: string) => execFileSync(
  "psql",
  [ADMIN_DB_URL, "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-c", query],
  { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] },
).trim();
const sqlJson = <T>(query: string): T => JSON.parse(sqlText(query)) as T;

type ReqRow = {
  id: string;
  version: number;
  status: string;
  normalized_email: string;
  created_clinic_id: string | null;
  invitation_id: string | null;
  invitation_delivery: string;
};
type PlanRow = { id: string; code: string; name: string };
type ApiResult = { status: number; body: { data?: unknown; error?: { code?: string; message?: string } } | null };

function getRequest(email: string): ReqRow {
  const row = sqlJson<ReqRow | null>(`
    SELECT COALESCE((
      SELECT json_build_object(
        'id', id, 'version', version, 'status', status, 'normalized_email', normalized_email,
        'created_clinic_id', created_clinic_id, 'invitation_id', invitation_id,
        'invitation_delivery', invitation_delivery)
      FROM signup_requests WHERE normalized_email = '${q(email)}'
      ORDER BY submitted_at DESC LIMIT 1
    ), 'null'::json)
  `);
  if (!row) throw new Error(`signup request not found for ${email}`);
  return row;
}

function getPlan(): PlanRow {
  return sqlJson<PlanRow>(`
    SELECT json_build_object('id', id, 'code', code, 'name', name)
    FROM plans WHERE code = 'e2e-growth'
  `);
}

let ipCounter = 10;
async function newContext(browser: Browser): Promise<BrowserContext> {
  ipCounter += 1;
  const context = await browser.newContext({
    baseURL: WEB_URL,
    extraHTTPHeaders: { "X-Forwarded-For": `198.51.100.${ipCounter}` },
  });
  return context;
}

async function login(page: Page, email: string, password: string, nextPath: string): Promise<void> {
  await page.goto(`/login?next=${encodeURIComponent(nextPath)}`);
  const button = page.getByRole("button", { name: /^Sign in/ });
  await expect(button).toBeEnabled({ timeout: 30_000 });
  await page.getByLabel("Clinic email").fill(email);
  await page.getByLabel("Password").fill(password);
  await button.click();
  await page.waitForURL(`**${nextPath}`, { timeout: 30_000 });
}

async function apiCall(page: Page, path: string, init: {
  method?: string;
  body?: unknown;
  headers?: Record<string, string>;
  csrf?: boolean;
} = {}): Promise<ApiResult> {
  return (await page.evaluate(async ({ path, init }) => {
    const headers: Record<string, string> = { ...(init.headers ?? {}) };
    if (init.body !== undefined) headers["Content-Type"] = "application/json";
    if (init.csrf) {
      const part = document.cookie.split("; ").find((cookie) => cookie.startsWith("csrf_token="));
      if (part) headers["X-CSRF-Token"] = decodeURIComponent(part.slice("csrf_token=".length));
    }
    const response = await fetch(path, {
      method: init.method ?? "GET",
      headers,
      credentials: "include",
      cache: "no-store",
      body: init.body === undefined ? undefined : JSON.stringify(init.body),
    });
    let body: unknown = null;
    try { body = await response.json(); } catch { body = null; }
    return { status: response.status, body };
  }, { path, init })) as ApiResult;
}

async function openSignups(page: Page): Promise<void> {
  await page.goto("/admin");
  await expect(page.getByRole("heading", { name: /Developer Console/i })).toBeVisible({ timeout: 30_000 });
  await page.getByRole("tab", { name: /^Signups/ }).click();
  await expect(page.getByRole("heading", { name: "Signup requests" })).toBeVisible();
}

async function openRequest(page: Page, clinicName: string): Promise<Locator> {
  const row = page.locator("#signups .inv-row").filter({ hasText: clinicName }).first();
  await expect(row).toBeVisible({ timeout: 15_000 });
  await row.click();
  const dialog = page.getByRole("dialog", { name: clinicName });
  await expect(dialog).toBeVisible();
  return dialog;
}

async function fillSetup(page: Page, tokenUrl: string, name: string): Promise<void> {
  await page.goto(tokenUrl);
  await expect(page.getByRole("heading", { name: /Set up your account/i })).toBeVisible({ timeout: 30_000 });
  await page.getByLabel("Your name").fill(name);
  await page.getByLabel("Password", { exact: true }).fill(ACTIVATION_PASSWORD);
  await page.getByLabel("Confirm password").fill(ACTIVATION_PASSWORD);
  await page.getByRole("button", { name: /Create account/ }).click();
}

async function submitSignup(page: Page, data: {
  clinic: string;
  owner: string;
  email: string;
  contact?: string;
  clinicType?: string;
}): Promise<string> {
  await page.goto("/signup");
  await expect(page.getByLabel("Clinic / business name")).toBeVisible();
  await page.getByLabel("Clinic / business name").fill(data.clinic);
  await page.getByLabel("Owner full name").fill(data.owner);
  await page.getByLabel("Owner email").fill(data.email);
  if (data.contact) await page.getByLabel(/Contact number/).fill(data.contact);
  if (data.clinicType) await page.getByLabel(/Clinic type/).selectOption(data.clinicType);
  await page.getByRole("button", { name: /Request access/ }).click();
  await expect(page.getByRole("heading", { name: /Request received/i })).toBeVisible({ timeout: 30_000 });
  const reference = (await page.locator("p").filter({ hasText: /^[A-Za-z0-9_-]{20,}$/ }).first().innerText()).trim();
  expect(reference.length).toBeGreaterThan(20);
  return reference;
}

type MainJourney = {
  clinic: string;
  owner: string;
  email: string;
  reference: string;
  setupUrl?: string;
  clinicId?: string;
  requestId?: string;
  plan?: PlanRow;
};
const main: MainJourney = { clinic: "", owner: "", email: "", reference: "" };

test.describe.configure({ mode: "serial" });
test.setTimeout(120_000);

test.describe("public signup — isolated real-backend E2E", () => {
  test.skip(!configured, "isolated signup E2E environment is not configured");

  test.beforeEach(() => {
    if (!configured) return;
    sqlText("DELETE FROM public_rate_limit_buckets");
  });

  test("public signup validation, status reference and duplicate privacy", async ({ browser }) => {
    main.clinic = `E2E Signup Clinic ${Date.now()}`;
    main.owner = "E2E Signup Owner";
    main.email = `signup-main-${Date.now()}@signup.test`;

    const context = await newContext(browser);
    const page = await context.newPage();
    await page.goto("/signup");

    // Missing required fields must be blocked by the browser before any request.
    await expect(page.getByLabel("Clinic / business name")).toBeVisible();
    await page.getByRole("button", { name: /Request access/ }).click();
    expect(await page.getByLabel("Clinic / business name").evaluate((el: HTMLInputElement) => el.validity.valueMissing)).toBe(true);
    await expect(page.getByRole("heading", { name: /Request received/i })).toHaveCount(0);

    // Invalid email shape must also be blocked client-side.
    await page.getByLabel("Clinic / business name").fill("E2E Invalid Email Clinic");
    await page.getByLabel("Owner full name").fill("E2E Owner");
    await page.getByLabel("Owner email").fill("not-an-email");
    await page.getByRole("button", { name: /Request access/ }).click();
    expect(await page.getByLabel("Owner email").evaluate((el: HTMLInputElement) => el.validity.typeMismatch)).toBe(true);

    // Valid submission.
    main.reference = await submitSignup(page, {
      clinic: main.clinic,
      owner: main.owner,
      email: main.email,
      contact: "+92 300 1234567",
      clinicType: "General practice",
    });
    await expect(page.getByText(/administrator will review/i)).toBeVisible();
    await expect(page.getByText(/No clinic or account is active yet/i)).toBeVisible();

    // Public reference resolves to a minimal, non-PII payload.
    const statusResponse = await page.goto(`/api/v1/public/signup-requests/${encodeURIComponent(main.reference)}`);
    expect(statusResponse?.status()).toBe(200);
    const statusPayload = JSON.parse(await page.locator("body").innerText()) as { data: Record<string, unknown> };
    expect(Object.keys(statusPayload.data).sort()).toEqual(["clinic_name", "reviewed_at", "status", "submitted_at"]);
    expect(statusPayload.data.status).toBe("pending");
    expect(statusPayload.data.clinic_name).toBe(main.clinic);
    const serialized = JSON.stringify(statusPayload);
    expect(serialized).not.toContain(main.email);
    expect(serialized).not.toContain("created_clinic_id");
    expect(serialized).not.toContain("reviewed_by");
    expect(serialized).not.toContain("\"id\"");

    // Duplicate submission: same email, different clinic name.
    await page.goto("/signup");
    const duplicateRef = await submitSignup(page, {
      clinic: `${main.clinic} duplicate`,
      owner: main.owner,
      email: main.email.toUpperCase(),
    });
    expect(duplicateRef).not.toBe(main.reference);
    const duplicateStatus = await page.goto(`/api/v1/public/signup-requests/${encodeURIComponent(duplicateRef)}`);
    expect(duplicateStatus?.status()).toBe(404);
    const originalStatus = await page.goto(`/api/v1/public/signup-requests/${encodeURIComponent(main.reference)}`);
    expect(originalStatus?.status()).toBe(200);

    expect(Number(sqlText(`SELECT count(*) FROM signup_requests WHERE normalized_email = '${q(main.email)}' AND status = 'pending'`))).toBe(1);

    // The applicant has no account and cannot log in before approval.
    const loginContext = await newContext(browser);
    const loginPage = await loginContext.newPage();
    await loginPage.goto("/login");
    await loginPage.getByLabel("Clinic email").fill(main.email);
    await loginPage.getByLabel("Password").fill("NotAnAccountPass1!");
    await loginPage.getByRole("button", { name: /^Sign in/ }).click();
    await expect(loginPage.locator(".workspace-alert[role='alert']")).toContainText(/email or password is not correct/i);
    await loginContext.close();
    await context.close();
  });

  test("admin approval with plan, persistence, owner activation and repeat refusal", async ({ browser }) => {
    expect(main.reference, "public signup journey must have created the request").toBeTruthy();
    const adminContext = await newContext(browser);
    const adminPage = await adminContext.newPage();
    await login(adminPage, ADMIN_EMAIL, ADMIN_PASSWORD, "/admin");
    await openSignups(adminPage);

    // Live statistics and the submitted request are present.
    await expect(adminPage.getByText("TOTAL", { exact: true }).first()).toBeVisible();
    await expect(adminPage.getByText("PENDING", { exact: true }).first()).toBeVisible();
    const search = adminPage.getByPlaceholder("Search clinic, owner or email…");
    await search.fill(main.clinic);
    await expect(adminPage.locator("#signups .inv-row").filter({ hasText: main.clinic }).first()).toBeVisible();
    await search.fill(main.email);
    await expect(adminPage.locator("#signups .inv-row").filter({ hasText: main.email }).first()).toBeVisible();
    await search.fill("");
    await adminPage.locator("#signups").getByRole("tab", { name: "Pending" }).click();

    // Browser refresh while viewing details must recover, not white-screen.
    let dialog = await openRequest(adminPage, main.clinic);
    await expect(dialog.getByLabel("Owner", { exact: true })).toHaveValue(main.owner);
    await expect(dialog.getByLabel("Email", { exact: true })).toHaveValue(main.email);
    await expect(dialog.getByText("No recorded actions yet")).toBeVisible();
    await adminPage.reload();
    await expect(adminPage.getByRole("heading", { name: /Developer Console/i })).toBeVisible({ timeout: 30_000 });
    await adminPage.getByRole("tab", { name: /^Signups/ }).click();
    dialog = await openRequest(adminPage, main.clinic);

    const plan = getPlan();
    main.plan = plan;
    await dialog.getByLabel(/Assign plan/).selectOption(plan.code);
    const approve = dialog.getByRole("button", { name: /Approve & create clinic/ });
    const approveVisual = dialog.locator("button.button-primary").first();

    // Deliberately slow the API response so the loading state is observable.
    const approvePattern = /\/api\/v1\/admin\/signup-requests\/[^/]+\/approve$/;
    await adminPage.route(approvePattern, async (route) => {
      await new Promise((resolve) => setTimeout(resolve, 800));
      await route.continue();
    });
    const approveResponse = adminPage.waitForResponse((response) =>
      response.request().method() === "POST" && /\/api\/v1\/admin\/signup-requests\/[^/]+\/approve$/.test(response.url()),
    );
    await approve.click();
    await expect(approveVisual).toHaveText(/Working/);
    expect((await approveResponse).status()).toBe(201);
    await adminPage.unroute(approvePattern);

    await expect(dialog.getByText(/No email provider is configured/i)).toBeVisible();
    await expect(dialog.getByText("Not sent — no mail provider", { exact: true })).toBeVisible();
    await expect(dialog.locator(".admin-drawer-status")).toHaveText("APPROVED");
    await expect(dialog.getByText("signup_request.approve").first()).toBeVisible();
    const setupUrl = (await dialog.locator("code").filter({ hasText: /\/setup\/staff\?token=/ }).innerText()).trim();
    expect(setupUrl).toContain("/setup/staff?token=");
    main.setupUrl = setupUrl;

    const request = getRequest(main.email);
    main.requestId = request.id;
    main.clinicId = request.created_clinic_id ?? "";
    expect(request.status).toBe("approved");
    expect(request.created_clinic_id).toBeTruthy();
    expect(request.invitation_id).toBeTruthy();
    expect(request.invitation_delivery).toBe("manual");
    expect(Number(sqlText(`SELECT count(*) FROM clinics WHERE id = '${request.created_clinic_id}'`))).toBe(1);
    expect(Number(sqlText(`SELECT count(*) FROM staff_invitations WHERE clinic_id = '${request.created_clinic_id}' AND intended_normalized_email = '${q(main.email)}' AND intended_role = 'owner' AND consumed_at IS NULL`))).toBe(1);
    const subscription = sqlJson<{ plan_id: string; status: string }>(`
      SELECT json_build_object('plan_id', plan_id, 'status', status)
      FROM clinic_subscriptions WHERE clinic_id = '${request.created_clinic_id}'
    `);
    expect(subscription.plan_id).toBe(plan.id);
    expect(subscription.status).toBe("trialing");
    expect(Number(sqlText(`SELECT count(*) FROM clinic_subscriptions WHERE clinic_id = '${request.created_clinic_id}'`))).toBe(1);

    // Approved request survives a page refresh and is visible under the Approved filter.
    await adminPage.reload();
    await expect(adminPage.getByRole("heading", { name: /Developer Console/i })).toBeVisible({ timeout: 30_000 });
    await adminPage.getByRole("tab", { name: /^Signups/ }).click();
    await adminPage.locator("#signups").getByRole("tab", { name: "Approved" }).click();
    const approvedDialog = await openRequest(adminPage, main.clinic);
    await expect(approvedDialog.locator(".admin-drawer-status")).toHaveText("APPROVED");
    await expect(approvedDialog.getByLabel("Email", { exact: true })).toHaveValue(main.email);

    // A repeated approval is refused and creates nothing.
    const retry = await apiCall(adminPage, `/api/v1/admin/signup-requests/${request.id}/approve`, {
      method: "POST", csrf: true, body: { expected_version: 1, plan_code: plan.code },
    });
    expect(retry.status).toBe(409);
    expect(Number(sqlText(`SELECT count(*) FROM clinics WHERE id = '${request.created_clinic_id}'`))).toBe(1);
    expect(Number(sqlText(`SELECT count(*) FROM staff_invitations WHERE clinic_id = '${request.created_clinic_id}'`))).toBe(1);
    expect(Number(sqlText(`SELECT count(*) FROM clinic_subscriptions WHERE clinic_id = '${request.created_clinic_id}'`))).toBe(1);

    // Owner activation through the real setup page, then a normal login.
    const ownerContext = await newContext(browser);
    const ownerPage = await ownerContext.newPage();
    await fillSetup(ownerPage, setupUrl, "E2E Activated Owner");
    await expect(ownerPage.getByRole("heading", { name: /Welcome aboard/i })).toBeVisible({ timeout: 30_000 });
    await ownerPage.getByRole("link", { name: /Sign in/ }).click();
    await ownerPage.waitForURL("**/login");
    await ownerPage.getByLabel("Clinic email").fill(main.email);
    await ownerPage.getByLabel("Password").fill(ACTIVATION_PASSWORD);
    await ownerPage.getByRole("button", { name: /^Sign in/ }).click();
    await ownerPage.waitForURL("**/dashboard", { timeout: 30_000 });

    const me = await apiCall(ownerPage, "/api/v1/auth/me");
    expect(me.status).toBe(200);
    const session = (me.body as { data: { clinic_id: string; clinic_slug: string; permissions: string[] } }).data;
    expect(session.clinic_id).toBe(request.created_clinic_id);
    expect(session.clinic_slug).toContain("e2e-signup-clinic");
    expect(session.permissions).toContain("patient.read");
    expect(session.permissions).toContain("billing.read");
    await ownerPage.goto("/patients");
    await expect(ownerPage.getByRole("heading", { name: /Patients/i }).first()).toBeVisible({ timeout: 30_000 });

    // The same (now consumed) invitation cannot be used again.
    const consumedContext = await newContext(browser);
    const consumedPage = await consumedContext.newPage();
    await fillSetup(consumedPage, setupUrl, "E2E Replay Owner");
    await expect(consumedPage.locator(".workspace-alert[role='alert']")).toContainText(/invalid or expired/i);
    await consumedContext.close();
    await ownerContext.close();
    await adminContext.close();
  });

  test("rejection, admin authorization, CSRF refusal and multi-tenant isolation", async ({ browser }) => {
    const rejection = {
      clinic: `E2E Rejected Clinic ${Date.now()}`,
      owner: "E2E Rejected Owner",
      email: `reject-${Date.now()}@signup.test`,
    };
    const signupContext = await newContext(browser);
    const signupPage = await signupContext.newPage();
    await submitSignup(signupPage, rejection);
    await signupContext.close();

    const adminContext = await newContext(browser);
    const adminPage = await adminContext.newPage();
    await login(adminPage, ADMIN_EMAIL, ADMIN_PASSWORD, "/admin");
    await openSignups(adminPage);
    const dialog = await openRequest(adminPage, rejection.clinic);
    const rejectionRequest = getRequest(rejection.email);

    // Backend CSRF enforcement is real, not just a frontend guard.
    const noCsrf = await apiCall(adminPage, `/api/v1/admin/signup-requests/${rejectionRequest.id}/reject`, {
      method: "POST", body: { expected_version: rejectionRequest.version, reason: "not allowed" },
    });
    expect(noCsrf.status).toBe(403);
    expect(noCsrf.body?.error?.code).toBe("CSRF_REQUIRED");
    const badCsrf = await apiCall(adminPage, `/api/v1/admin/signup-requests/${rejectionRequest.id}/reject`, {
      method: "POST", headers: { "X-CSRF-Token": "not-a-valid-token" },
      body: { expected_version: rejectionRequest.version, reason: "not allowed" },
    });
    expect(badCsrf.status).toBe(403);
    expect(badCsrf.body?.error?.code).toBe("CSRF_INVALID");

    // Rejection without a reason is blocked by the form.
    const rejectButton = dialog.getByRole("button", { name: /Reject request/ });
    await expect(rejectButton).toBeDisabled();
    await dialog.getByLabel("Reason").fill("Duplicate clinic details in the isolated E2E run.");
    const rejectResponse = adminPage.waitForResponse((response) =>
      response.request().method() === "POST" && /\/reject$/.test(response.url()),
    );
    await rejectButton.click();
    expect((await rejectResponse).status()).toBe(200);
    await expect(adminPage.getByText("Request rejected.")).toBeVisible();
    await expect(dialog).toHaveCount(0);

    await adminPage.locator("#signups").getByRole("tab", { name: "Rejected" }).click();
    const rejectedDialog = await openRequest(adminPage, rejection.clinic);
    await expect(rejectedDialog.locator(".admin-drawer-status")).toHaveText("REJECTED");
    await expect(rejectedDialog.getByLabel("Rejection reason")).toHaveValue(/Duplicate clinic details/);
    await expect(rejectedDialog.getByText("signup_request.reject").first()).toBeVisible();

    const rejected = getRequest(rejection.email);
    expect(rejected.status).toBe("rejected");
    expect(rejected.created_clinic_id).toBeNull();
    expect(rejected.invitation_id).toBeNull();
    expect(Number(sqlText(`SELECT count(*) FROM clinics WHERE name = '${q(rejection.clinic)}'`))).toBe(0);
    expect(Number(sqlText(`SELECT count(*) FROM staff_invitations WHERE intended_normalized_email = '${q(rejection.email)}'`))).toBe(0);
    expect(Number(sqlText(`SELECT count(*) FROM clinic_subscriptions cs JOIN signup_requests sr ON sr.created_clinic_id = cs.clinic_id WHERE sr.normalized_email = '${q(rejection.email)}'`))).toBe(0);

    const approveRejected = await apiCall(adminPage, `/api/v1/admin/signup-requests/${rejected.id}/approve`, {
      method: "POST", csrf: true, body: { expected_version: rejected.version },
    });
    expect(approveRejected.status).toBe(409);
    await adminContext.close();

    // A normal clinic owner sees no admin UI and is refused by the backend.
    const ownerContext = await newContext(browser);
    const ownerPage = await ownerContext.newPage();
    await login(ownerPage, OWNER_A_EMAIL, OWNER_PASSWORD, "/dashboard");
    await ownerPage.goto("/admin");
    await expect(ownerPage.getByText(/Access restricted/i)).toBeVisible({ timeout: 30_000 });
    await expect(ownerPage.getByRole("tab", { name: /^Signups/ })).toHaveCount(0);
    const forbidden = await apiCall(ownerPage, "/api/v1/admin/signup-requests");
    expect(forbidden.status).toBe(403);

    // Real tenant isolation: each owner creates a patient in their own clinic.
    const patientA = `E2E Alpha Patient ${Date.now()}`;
    const patientB = `E2E Beta Patient ${Date.now()}`;
    const createA = await apiCall(ownerPage, "/api/v1/patients", { method: "POST", csrf: true, body: { full_name: patientA } });
    expect(createA.status).toBe(201);
    const patientAId = (createA.body as { data: { id: string } }).data.id;
    expect((await apiCall(ownerPage, `/api/v1/patients/${patientAId}`)).status).toBe(200);

    const ownerBContext = await newContext(browser);
    const ownerBPage = await ownerBContext.newPage();
    await login(ownerBPage, OWNER_B_EMAIL, OWNER_PASSWORD, "/dashboard");
    const createB = await apiCall(ownerBPage, "/api/v1/patients", { method: "POST", csrf: true, body: { full_name: patientB } });
    expect(createB.status).toBe(201);
    const patientBId = (createB.body as { data: { id: string } }).data.id;
    expect((await apiCall(ownerBPage, `/api/v1/patients/${patientBId}`)).status).toBe(200);

    // Cross-tenant IDs fail even with a caller-supplied clinic hint.
    expect((await apiCall(ownerPage, `/api/v1/patients/${patientBId}`)).status).toBe(404);
    expect((await apiCall(ownerBPage, `/api/v1/patients/${patientAId}`)).status).toBe(404);
    expect((await apiCall(ownerPage, `/api/v1/patients/${patientBId}?clinic_id=${q(main.clinicId ?? "")}`)).status).toBe(404);
    expect((await apiCall(ownerPage, `/api/v1/patients/${patientBId}`, { headers: { "X-Clinic-Id": main.clinicId ?? "" } })).status).toBe(404);
    const listA = await apiCall(ownerPage, "/api/v1/patients?limit=100");
    expect(listA.status).toBe(200);
    expect(JSON.stringify(listA.body)).toContain(patientA);
    expect(JSON.stringify(listA.body)).not.toContain(patientB);

    await ownerPage.goto("/patients");
    await expect(ownerPage.getByText(patientA).first()).toBeVisible({ timeout: 30_000 });
    await expect(ownerPage.getByText(patientB)).toHaveCount(0);
    await ownerBContext.close();
    await ownerContext.close();
  });

  test("resend revocation, invalid/expired invitations and failure edges", async ({ browser }) => {
    const resend = {
      clinic: `E2E Resend Clinic ${Date.now()}`,
      owner: "E2E Resend Owner",
      email: `resend-${Date.now()}@signup.test`,
    };
    const signupContext = await newContext(browser);
    const signupPage = await signupContext.newPage();
    await submitSignup(signupPage, resend);
    await signupContext.close();

    const adminContext = await newContext(browser);
    const adminPage = await adminContext.newPage();
    await login(adminPage, ADMIN_EMAIL, ADMIN_PASSWORD, "/admin");
    await openSignups(adminPage);
    let dialog = await openRequest(adminPage, resend.clinic);
    const plan = getPlan();
    await dialog.getByLabel(/Assign plan/).selectOption(plan.code);
    await dialog.getByRole("button", { name: /Approve & create clinic/ }).click();
    await expect(dialog.getByText(/No email provider is configured/i)).toBeVisible();
    const firstSetup = (await dialog.locator("code").filter({ hasText: /\/setup\/staff\?token=/ }).innerText()).trim();
    const request = getRequest(resend.email);
    expect(request.created_clinic_id).toBeTruthy();

    const resendResponse = adminPage.waitForResponse((response) =>
      response.request().method() === "POST" && /\/resend-invitation$/.test(response.url()),
    );
    await dialog.getByRole("button", { name: /Re-send owner invitation/ }).click();
    expect((await resendResponse).status()).toBe(201);
    await expect(dialog.getByText(/No email provider is configured/i)).toBeVisible();
    const secondSetup = (await dialog.locator("code").filter({ hasText: /\/setup\/staff\?token=/ }).innerText()).trim();
    expect(secondSetup).not.toBe(firstSetup);
    expect(Number(sqlText(`SELECT count(*) FROM staff_invitations WHERE clinic_id = '${request.created_clinic_id}' AND consumed_at IS NULL AND revoked_at IS NULL`))).toBe(1);

    // The first link was revoked by the resend; the replacement works.
    const revokedContext = await newContext(browser);
    const revokedPage = await revokedContext.newPage();
    await fillSetup(revokedPage, firstSetup, "E2E Revoked Owner");
    await expect(revokedPage.locator(".workspace-alert[role='alert']")).toContainText(/invalid or expired/i);
    await revokedContext.close();

    const replacementContext = await newContext(browser);
    const replacementPage = await replacementContext.newPage();
    await fillSetup(replacementPage, secondSetup, "E2E Resent Owner");
    await expect(replacementPage.getByRole("heading", { name: /Welcome aboard/i })).toBeVisible({ timeout: 30_000 });
    await replacementContext.close();

    // Invalid token.
    const invalidContext = await newContext(browser);
    const invalidPage = await invalidContext.newPage();
    await fillSetup(invalidPage, "/setup/staff?token=this-is-not-a-valid-token", "E2E Invalid Owner");
    await expect(invalidPage.locator(".workspace-alert[role='alert']")).toContainText(/invalid or expired/i);
    await invalidContext.close();

    // Expired token: approve a fresh request, then expire its invitation in the isolated DB.
    const expired = {
      clinic: `E2E Expired Clinic ${Date.now()}`,
      owner: "E2E Expired Owner",
      email: `expired-${Date.now()}@signup.test`,
    };
    const expiredSignupContext = await newContext(browser);
    const expiredSignupPage = await expiredSignupContext.newPage();
    await submitSignup(expiredSignupPage, expired);
    await expiredSignupContext.close();
    await openSignups(adminPage);
    dialog = await openRequest(adminPage, expired.clinic);
    await dialog.getByLabel(/Assign plan/).selectOption(plan.code);
    await dialog.getByRole("button", { name: /Approve & create clinic/ }).click();
    await expect(dialog.getByText(/No email provider is configured/i)).toBeVisible();
    const expiredSetup = (await dialog.locator("code").filter({ hasText: /\/setup\/staff\?token=/ }).innerText()).trim();
    const expiredRequest = getRequest(expired.email);
    sqlText(`UPDATE staff_invitations SET expires_at = now() - interval '1 hour' WHERE clinic_id = '${expiredRequest.created_clinic_id}' AND intended_normalized_email = '${q(expired.email)}'`);
    const expiredContext = await newContext(browser);
    const expiredPage = await expiredContext.newPage();
    await fillSetup(expiredPage, expiredSetup, "E2E Expired Link Owner");
    await expect(expiredPage.locator(".workspace-alert[role='alert']")).toContainText(/invalid or expired/i);
    await expiredContext.close();

    // Network failure during signup must be visible, not a false success.
    const networkContext = await newContext(browser);
    const networkPage = await networkContext.newPage();
    await networkPage.route("**/api/v1/public/signup-requests", (route) => route.abort("failed"));
    await networkPage.goto("/signup");
    await networkPage.getByLabel("Clinic / business name").fill("E2E Network Failure Clinic");
    await networkPage.getByLabel("Owner full name").fill("E2E Network Owner");
    await networkPage.getByLabel("Owner email").fill(`network-${Date.now()}@signup.test`);
    await networkPage.getByRole("button", { name: /Request access/ }).click();
    await expect(networkPage.getByText("Failed to fetch", { exact: true })).toBeVisible();
    await expect(networkPage.getByRole("heading", { name: /Request received/i })).toHaveCount(0);
    await networkContext.close();

    // Admin session expiration during an action redirects to login and creates nothing.
    const sessionClinic = `E2E Session Clinic ${Date.now()}`;
    const sessionEmail = `session-${Date.now()}@signup.test`;
    const sessionSignupContext = await newContext(browser);
    const sessionSignupPage = await sessionSignupContext.newPage();
    await submitSignup(sessionSignupPage, { clinic: sessionClinic, owner: "E2E Session Owner", email: sessionEmail });
    await sessionSignupContext.close();
    await openSignups(adminPage);
    dialog = await openRequest(adminPage, sessionClinic);
    await adminContext.clearCookies();
    await dialog.getByRole("button", { name: /Approve & create clinic/ }).click();
    await adminPage.waitForURL("**/login**", { timeout: 30_000 });
    const stillPending = getRequest(sessionEmail);
    expect(stillPending.status).toBe("pending");
    expect(stillPending.created_clinic_id).toBeNull();
    expect(Number(sqlText(`SELECT count(*) FROM clinics WHERE name = '${q(sessionClinic)}'`))).toBe(0);
    await adminContext.close();
  });
});
