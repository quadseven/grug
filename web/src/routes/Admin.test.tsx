import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { Admin } from "./Admin";

interface UserFixture {
  github_user_id: number;
  login: string;
  role: "admin" | "user";
  tier: string;
  allowlisted: boolean;
  allowlisted_by?: string;
  last_login_at?: string;
}

let users: UserFixture[];
let patches: { userId: number; body: Record<string, unknown> }[];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function mockAdminApi(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = new URL(typeof input === "string" ? input : input.toString());
  const path = url.pathname;
  const method = (init?.method ?? "GET").toUpperCase();

  if (path === "/api/v1/me") {
    return Promise.resolve(json({ authenticated: true, github_user_id: 1, login: "big-grug", role: "admin" }));
  }
  if (path === "/api/v1/admin/users" && method === "GET") {
    return Promise.resolve(json({ users }));
  }
  if (path === "/api/v1/admin/installations" && method === "GET") {
    return Promise.resolve(json({ installations: [] }));
  }
  const patchMatch = path.match(/^\/api\/v1\/admin\/users\/(\d+)$/);
  if (patchMatch && method === "PATCH") {
    const userId = Number(patchMatch[1]);
    const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
    patches.push({ userId, body });
    users = users.map((u) => (u.github_user_id === userId ? { ...u, ...body } : u));
    return Promise.resolve(json(users.find((u) => u.github_user_id === userId)));
  }
  return Promise.resolve(json({ detail: `unmocked ${method} ${path}` }, 404));
}

function mountAdmin() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/admin"]}>
        <Admin />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  users = [
    { github_user_id: 1, login: "big-grug", role: "admin", tier: "pro", allowlisted: true, allowlisted_by: "system" },
    { github_user_id: 2, login: "cave-user", role: "user", tier: "free", allowlisted: false },
  ];
  patches = [];
  vi.stubGlobal("fetch", vi.fn(mockAdminApi));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Admin accessible controls (WCAG 2.1.1 / 4.1.2)", () => {
  it("renders Sign out and allowlist switches as native buttons with descriptive labels", async () => {
    mountAdmin();

    const signOut = await screen.findByRole("button", { name: "Sign out" });
    expect(signOut.tagName).toBe("BUTTON");
    expect(signOut.getAttribute("type")).toBe("button");

    const allowSwitch = await screen.findByRole("switch", { name: "Toggle allowlist for cave-user" });
    expect(allowSwitch.tagName).toBe("BUTTON");
    expect(allowSwitch.getAttribute("type")).toBe("button");
    expect(allowSwitch.getAttribute("aria-checked")).toBe("false");
    // WCAG 4.1.2 / H44: switch must not be wrapped in an invalid <label> element.
    expect(allowSwitch.closest("label")).toBeNull();

    await act(async () => {
      fireEvent.click(allowSwitch);
    });

    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ userId: 2, body: { allowlisted: true } });
    await waitFor(async () =>
      expect((await screen.findByRole("switch", { name: "Toggle allowlist for cave-user" })).getAttribute("aria-checked")).toBe("true"),
    );
  });

  // WCAG 2.2 SC 4.1.2 / ARIA14: each UserRow role <select> must expose a username-scoped accessible name.
  it("labels each UserRow role select with the target user login and dispatches role updates", async () => {
    mountAdmin();

    const selfRole = (await screen.findByRole("combobox", { name: "Role for big-grug" })) as HTMLSelectElement;
    expect(selfRole.disabled).toBe(true);
    expect(selfRole.value).toBe("admin");

    const userRole = screen.getByRole("combobox", { name: "Role for cave-user" }) as HTMLSelectElement;
    expect(userRole.disabled).toBe(false);
    expect(userRole.value).toBe("user");

    await act(async () => {
      fireEvent.change(userRole, { target: { value: "admin" } });
    });

    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ userId: 2, body: { role: "admin" } });
  });
});

// WCAG 2.2 SC 4.1.3 (Status Messages, Techniques ARIA22 / ARIA19):
// Users and Installations loading states must use role="status" and load
// failure banners must use role="alert".
describe("Admin ARIA status and alert regions (WCAG 2.2 SC 4.1.3)", () => {
  function cardFor(title: string): HTMLElement {
    const head = Array.from(document.querySelectorAll(".card-head")).find((el) =>
      el.textContent?.trim().startsWith(title),
    );
    expect(head).toBeTruthy();
    return head!.closest(".card") as HTMLElement;
  }

  it("renders role='status' for Users and Installations while loading", async () => {
    const never = () => new Promise<Response>(() => {});
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        if (path === "/api/v1/admin/users" || path === "/api/v1/admin/installations") {
          return never();
        }
        return mockAdminApi(input, init);
      }),
    );

    mountAdmin();
    await screen.findByRole("button", { name: "Sign out" });

    const usersCard = cardFor("Users");
    const installsCard = cardFor("Installations");

    expect(within(usersCard).getByRole("status").textContent).toContain("loading");
    expect(within(installsCard).getByRole("status").textContent).toContain("loading");
  });

  it("renders role='alert' when Users or Installations fail to load", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        if (path === "/api/v1/admin/users") {
          return Promise.resolve(json({ detail: "users error" }, 500));
        }
        if (path === "/api/v1/admin/installations") {
          return Promise.resolve(json({ detail: "installations error" }, 500));
        }
        return mockAdminApi(input, init);
      }),
    );

    mountAdmin();
    await screen.findByRole("button", { name: "Sign out" });

    const usersCard = cardFor("Users");
    const installsCard = cardFor("Installations");

    await waitFor(() => {
      expect(within(usersCard).getByRole("alert").textContent).toContain("failed to load users");
      expect(within(installsCard).getByRole("alert").textContent).toContain("failed to load installations");
    });
  });
});

// WCAG 2.2 SC 2.4.1 (Bypass Blocks), SC 2.4.2 (Page Titled / G88), and
// SC 1.3.1 (Info and Relationships / ARIA11 / ARIA13): Admin renders inside
// PageShell during both loading and loaded states.
describe("Admin PageShell landmarks and document.title (WCAG 2.2 SC 2.4.1 / 2.4.2 / 1.3.1)", () => {
  it("keeps PageShell landmarks, skip link, and document.title rendered while me.isLoading", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => {})));

    mountAdmin();

    expect(document.title).toBe("Admin - Grug");
    expect(screen.getByRole("link", { name: "Skip to main content" }).getAttribute("href")).toBe("#main-content");
    expect(screen.getByRole("banner")).toBeTruthy();
    expect(screen.getByRole("navigation", { name: "Primary" })).toBeTruthy();
    const mains = screen.getAllByRole("main");
    expect(mains).toHaveLength(1);
    expect(mains[0].id).toBe("main-content");
    expect(within(mains[0]).getByRole("status").textContent).toContain("loading");
    expect(screen.getByRole("contentinfo")).toBeTruthy();
  });

  it("renders skip link, Announcements region, single main, and Admin - Grug title when loaded", async () => {
    mountAdmin();
    await screen.findByRole("button", { name: "Sign out" });

    expect(document.title).toBe("Admin - Grug");
    expect(screen.getByRole("link", { name: "Skip to main content" }).getAttribute("href")).toBe("#main-content");
    expect(screen.getByRole("region", { name: "Announcements" })).toBeTruthy();
    expect(screen.getByRole("navigation", { name: "Primary" })).toBeTruthy();

    const mains = screen.getAllByRole("main");
    expect(mains).toHaveLength(1);
    expect(mains[0].id).toBe("main-content");
    expect(mains[0].getAttribute("tabindex")).toBe("-1");

    const footer = screen.getByRole("contentinfo");
    expect(within(footer).getByRole("link", { name: "Privacy" }).getAttribute("href")).toBe("/privacy");
    expect(within(footer).getByRole("link", { name: "Terms" }).getAttribute("href")).toBe("/terms");
  });
});
