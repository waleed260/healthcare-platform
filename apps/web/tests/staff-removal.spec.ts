import { test, expect } from "./fixtures";
import type { Page } from "@playwright/test";

type User = { id: string; display_name: string; normalized_email: string; status: string; last_login_at: string | null; version: number; archived_at: string | null };

const user = (id: string, name: string, extra: Partial<User> = {}): User => ({
  id, display_name: name, normalized_email: `${id}@clinic.test`, status: "active", last_login_at: null, version: 1, archived_at: null, ...extra,
});

/** Mocked staff API that tracks archive/restore calls; `fail` makes those calls return an error. */
function mockStaffApi(page: Page, options: { fail?: { status: number; code: string; message: string } } = {}) {
  const state = {
    users: [user("admin-1", "Ada Owner"), user("recep-1", "Rae Reception")],
    calls: [] as { path: string; body: Record<string, unknown> }[],
  };
  page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    let data: unknown = [];
    const lifecycle = path.match(/\/staff\/users\/([^/]+)\/(archive|restore)$/);
    if (lifecycle && request.method() === "POST") {
      state.calls.push({ path, body: JSON.parse(request.postData() ?? "{}") });
      if (options.fail) {
        await route.fulfill({ status: options.fail.status, contentType: "application/json", body: JSON.stringify({ error: { code: options.fail.code, message: options.fail.message } }) });
        return;
      }
      const target = state.users.find((u) => u.id === lifecycle[1])!;
      target.archived_at = lifecycle[2] === "archive" ? new Date().toISOString() : null;
      target.status = "deactivated";
      target.version += 1;
      data = target;
    } else if (path.endsWith("/auth/me")) {
      data = { clinic_id: "clinic-1", user_id: "admin-1", permissions: ["staff.read", "staff.manage", "clinic.read"] };
    } else if (path.endsWith("/staff/users")) {
      const archived = url.searchParams.get("archived") === "true";
      data = state.users.filter((u) => (u.archived_at !== null) === archived);
    } else if (path.endsWith("/staff/roles")) {
      data = [{ id: "role-owner", name: "owner", is_system: true, permissions: [] }];
    }
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ data, meta: { request_id: "test" } }) });
  });
  return state;
}

const row = (page: Page, name: string) => page.locator("article.invoice-row", { has: page.getByRole("heading", { name }) });
const removedSection = (page: Page) => page.locator("div.manage-page-pending-invites", { hasText: "REMOVED STAFF" });

test("remove asks first, cancel sends nothing, confirm archives and restore brings them back", async ({ page }) => {
  const state = mockStaffApi(page);
  await page.goto("/manage?tab=staff");
  await expect(row(page, "Rae Reception")).toBeVisible();

  // The signed-in owner cannot remove themselves.
  await expect(row(page, "Ada Owner").getByRole("button", { name: "Remove" })).toHaveCount(0);

  await row(page, "Rae Reception").getByRole("button", { name: "Remove" }).click();
  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toContainText("Remove Rae Reception?");
  await expect(dialog).toContainText("recep-1@clinic.test");
  await expect(dialog).toContainText(/lose access/);
  await expect(dialog).toContainText(/clinical records and audit history are kept/);
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  expect(state.calls).toHaveLength(0);

  await row(page, "Rae Reception").getByRole("button", { name: "Remove" }).click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Remove" }).click();
  await expect(page.getByText("Rae Reception was removed from the staff list.")).toBeVisible();
  expect(state.calls).toEqual([{ path: "/api/v1/staff/users/recep-1/archive", body: { expected_version: 1 } }]);

  // Gone from the active roster, listed under Removed staff with Restore.
  await expect(page.locator("article.invoice-row", { hasText: "Suspend" }).filter({ hasText: "Rae Reception" })).toHaveCount(0);
  const removed = removedSection(page);
  await expect(removed.getByRole("heading", { name: "Rae Reception" })).toBeVisible();

  await removed.getByRole("button", { name: "Restore" }).click();
  await expect(page.getByRole("alertdialog")).toContainText(/come back deactivated/);
  await page.getByRole("alertdialog").getByRole("button", { name: "Restore" }).click();
  await expect(page.getByText(/Rae Reception was restored as deactivated/)).toBeVisible();
  expect(state.calls[1]).toEqual({ path: "/api/v1/staff/users/recep-1/restore", body: { expected_version: 2 } });
  await expect(removedSection(page)).toHaveCount(0);
  await expect(row(page, "Rae Reception").getByRole("button", { name: "Reactivate" })).toBeVisible();
});

test("a failed removal shows the server's reason and keeps the member listed", async ({ page }) => {
  const state = mockStaffApi(page, { fail: { status: 409, code: "LAST_OWNER_REQUIRED", message: "A clinic must retain one active owner." } });
  await page.goto("/manage?tab=staff");
  await row(page, "Rae Reception").getByRole("button", { name: "Remove" }).click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Remove" }).click();

  await expect(page.getByText("A clinic must retain one active owner.")).toBeVisible();
  await expect(page.getByText(/was removed from the staff list/)).toHaveCount(0);
  await expect(row(page, "Rae Reception").getByRole("button", { name: "Remove" })).toBeEnabled();
  await expect(removedSection(page)).toHaveCount(0);
  expect(state.calls).toHaveLength(1);
});
