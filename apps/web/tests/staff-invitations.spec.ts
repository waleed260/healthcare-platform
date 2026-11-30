import { test, expect } from "./fixtures";
import type { Page } from "@playwright/test";

const SETUP_URL = "https://app.example.test/setup/staff?token=one-time-token";

type Invite = { id: string; email: string; role_name: string; status: string; created_at: string; expires_at: string };

function mockManageApi(page: Page, options: { createStatus?: number; createError?: string; delayMs?: number; invitations?: Invite[] } = {}) {
  const state = { posts: 0, bodies: [] as Record<string, unknown>[], invitations: [...(options.invitations ?? [])] };
  page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    let data: unknown = [];
    let status = 200;
    if (path.endsWith("/auth/me")) {
      data = { clinic_id: "clinic-1", user_id: "admin-1", permissions: ["staff.read", "staff.manage", "clinic.read"] };
    } else if (path.endsWith("/staff/invitations") && request.method() === "POST") {
      state.posts += 1;
      state.bodies.push(JSON.parse(request.postData() ?? "{}"));
      if (options.delayMs) await new Promise((resolve) => setTimeout(resolve, options.delayMs));
      if (options.createStatus && options.createStatus >= 400) {
        status = options.createStatus;
        data = undefined;
        await route.fulfill({
          status,
          contentType: "application/json",
          body: JSON.stringify({ error: { code: "CONFLICT", message: options.createError ?? "The invitation could not be created." } }),
        });
        return;
      }
      const body = state.bodies[state.bodies.length - 1];
      const invitation = { id: `inv-${state.posts}`, email: String(body.email), role_name: String(body.role_name), status: "pending", created_at: new Date().toISOString(), expires_at: new Date(Date.now() + 86_400_000).toISOString() };
      state.invitations.unshift(invitation);
      data = { setup_url: SETUP_URL, email: invitation.email, role_name: invitation.role_name, expires_in_seconds: 86_400 };
      status = 201;
    } else if (path.endsWith("/staff/invitations") && request.method() === "GET") {
      data = state.invitations;
    } else if (path.endsWith("/reissue")) {
      data = { setup_url: `${SETUP_URL}-reissued`, email: "old.invite@clinic.test", role_name: "receptionist", expires_in_seconds: 86_400 };
      status = 201;
    } else if (path.endsWith("/staff/roles")) {
      data = [
        { id: "role-reception", name: "receptionist", is_system: true, permissions: [] },
        { id: "role-doctor", name: "doctor", is_system: true, permissions: [] },
        { id: "role-owner", name: "owner", is_system: true, permissions: [] },
      ];
    } else if (path.endsWith("/staff/users") || path.endsWith("/staff/permissions")) {
      data = [];
    }
    await route.fulfill({ status, contentType: "application/json", body: JSON.stringify({ data, meta: { request_id: "test" } }) });
  });
  return state;
}

async function grantClipboard(page: Page, mode: "allow" | "deny") {
  await page.addInitScript((allow) => {
    const store: { copied?: string } = {};
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: (value: string) => {
          if (!allow) return Promise.reject(new Error("Clipboard permission denied"));
          store.copied = value;
          (window as unknown as { __copied: string }).__copied = value;
          return Promise.resolve();
        },
      },
    });
  }, mode === "allow");
}

async function openInviteForm(page: Page) {
  await page.goto("/manage?tab=staff");
  await page.getByRole("button", { name: /Invite staff/ }).click();
  await expect(page.getByRole("dialog", { name: "Invite staff member" })).toBeVisible();
}

test("creating an invitation shows the setup link instead of claiming an email was sent", async ({ page }) => {
  await grantClipboard(page, "allow");
  const state = mockManageApi(page);
  await openInviteForm(page);

  await page.getByLabel("Email address").fill("doctor@clinic.test");
  await page.getByLabel("Role").selectOption("doctor");
  await page.getByRole("button", { name: /Create invitation/ }).click();

  const dialog = page.getByRole("dialog", { name: "Invitation link ready" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByLabel("Setup link")).toHaveValue(SETUP_URL);
  await expect(dialog.getByText("doctor@clinic.test")).toBeVisible();
  await expect(dialog.getByText(/Role on acceptance:.*Doctor/)).toBeVisible();
  await expect(dialog.getByText(/copy this setup link and send it/i)).toBeVisible();
  await expect(dialog.getByText(/expires 24 hours after creation and works once/i)).toBeVisible();
  // No email provider is configured, so the UI must never claim delivery.
  await expect(page.getByText(/email sent/i)).toHaveCount(0);
  expect(state.bodies[0]).toMatchObject({ email: "doctor@clinic.test", role_name: "doctor" });

  await dialog.getByRole("button", { name: "Copy link" }).click();
  await expect(dialog.getByText("Link copied to clipboard.")).toBeVisible();
  expect(await page.evaluate(() => (window as unknown as { __copied?: string }).__copied)).toBe(SETUP_URL);

  // The new invitation appears in the list with its role and pending state.
  await expect(page.getByRole("heading", { name: "doctor@clinic.test" })).toBeVisible();
  await expect(page.getByText("Pending").first()).toBeVisible();

  // Closing the dialog discards the raw token from component state.
  await dialog.getByRole("button", { name: "Done" }).click();
  await expect(page.getByRole("dialog", { name: "Invitation link ready" })).toHaveCount(0);
  await openInviteForm(page);
  await expect(page.getByLabel("Setup link")).toHaveCount(0);
});

test("clipboard denial keeps the link visible and selectable", async ({ page }) => {
  await grantClipboard(page, "deny");
  mockManageApi(page);
  await openInviteForm(page);

  await page.getByLabel("Email address").fill("nurse@clinic.test");
  await page.getByRole("button", { name: /Create invitation/ }).click();

  const dialog = page.getByRole("dialog", { name: "Invitation link ready" });
  await dialog.getByRole("button", { name: "Copy link" }).click();
  await expect(dialog.getByText(/Couldn't copy automatically/)).toBeVisible();
  await expect(dialog.getByLabel("Setup link")).toHaveValue(SETUP_URL);
  await expect(dialog.getByText("Link copied to clipboard.")).toHaveCount(0);
});

test("a failed request keeps the form open and shows no success", async ({ page }) => {
  mockManageApi(page, { createStatus: 409, createError: "An invitation for this email is already pending." });
  await openInviteForm(page);

  await page.getByLabel("Email address").fill("duplicate@clinic.test");
  await page.getByRole("button", { name: /Create invitation/ }).click();

  await expect(page.getByText(/already pending/i)).toBeVisible();
  await expect(page.getByRole("dialog", { name: "Invitation link ready" })).toHaveCount(0);
  await expect(page.getByRole("dialog", { name: "Invite staff member" })).toBeVisible();
  await expect(page.getByLabel("Email address")).toHaveValue("duplicate@clinic.test");
});

test("double-clicking create sends a single invitation", async ({ page }) => {
  const state = mockManageApi(page, { delayMs: 300 });
  await openInviteForm(page);

  await page.getByLabel("Email address").fill("once@clinic.test");
  await page.getByRole("button", { name: /Create invitation/ }).dblclick();
  await expect(page.getByRole("dialog", { name: "Invitation link ready" })).toBeVisible();
  expect(state.posts).toBe(1);
});

test("an expired invitation can be replaced with a new link", async ({ page }) => {
  mockManageApi(page, {
    invitations: [{ id: "inv-old", email: "old.invite@clinic.test", role_name: "receptionist", status: "expired", created_at: "2026-11-01T08:00:00Z", expires_at: "2026-11-02T08:00:00Z" }],
  });
  await page.goto("/manage?tab=staff");
  await expect(page.getByText("Expired")).toBeVisible();

  await page.getByRole("button", { name: "New link" }).click();
  await page.getByRole("alertdialog").getByRole("button", { name: "New link" }).click();

  const dialog = page.getByRole("dialog", { name: "Invitation link ready" });
  await expect(dialog.getByLabel("Setup link")).toHaveValue(`${SETUP_URL}-reissued`);
  await expect(dialog.getByText("old.invite@clinic.test")).toBeVisible();
});
