import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { Dashboard, NOTIF, SKINS } from "./Dashboard";

// grug#1206: the Personas panel must read each persona's mode from the
// repo's real config and save a change with the config PUT, not with
// localStorage. The API is a stateful fetch mock: a PUT merges into the
// stored config, so a fresh mount ("reload") reads back what was saved.

type Cfg = Record<string, unknown>;

const REPO_ID = 101;
const OTHER_REPO_ID = 202;

function baseConfig(over: Cfg = {}): Cfg {
  return {
    tpm_enabled: true,
    guard_enabled: true,
    guard_blocking: false,
    enforcement_ruleset_id: 7,
    code_reviewer_enabled: true,
    code_reviewer_blocking: true,
    warder_enabled: false,
    warder_gate_blocking: false,
    sentinel_enabled: true,
    pulse_enabled: false,
    smasher_enabled: false,
    walkthrough_enabled: true,
    dep_watch_enabled: false,
    reopen_watch_enabled: false,
    guard_hygiene_watch_enabled: false,
    pulse_comment_nudge_enabled: false,
    issue_dor_enabled: false,
    check_run_reconcile_enabled: false,
    tpm_in_scope_blocking: false,
    tpm_open_box_blocking: false,
    ...over,
  };
}

let configs: Record<number, Cfg>;
let puts: { repoId: number; body: Cfg }[];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function mockApi(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = new URL(typeof input === "string" ? input : input.toString());
  const path = url.pathname;
  const method = (init?.method ?? "GET").toUpperCase();
  if (path === "/api/v1/me") {
    return Promise.resolve(json({ authenticated: true, login: "operator", role: "user" }));
  }
  if (path === "/api/v1/installations") {
    return Promise.resolve(json({
      installations: [{ install_id: 1, account_login: "acme", account_type: "Organization", installed_at: "2026-01-01T00:00:00Z" }],
    }));
  }
  if (path === "/api/v1/installations/1/repos") {
    return Promise.resolve(json({
      repos: [
        { repo_id: REPO_ID, full_name: "acme/app", private: false, default_branch: "main", config: configs[REPO_ID] },
        { repo_id: OTHER_REPO_ID, full_name: "acme/lib", private: false, default_branch: "main", config: configs[OTHER_REPO_ID] },
      ],
    }));
  }
  const cfgMatch = path.match(/^\/api\/v1\/installations\/1\/repos\/(\d+)\/config$/);
  if (cfgMatch && method === "PUT") {
    const repoId = Number(cfgMatch[1]);
    const body = JSON.parse(String(init?.body ?? "{}")) as Cfg;
    puts.push({ repoId, body });
    configs[repoId] = { ...configs[repoId], ...body };
    return Promise.resolve(json({ repo_id: repoId, full_name: "acme/app", config: configs[repoId] }));
  }
  if (path === "/api/v1/installations/1/enforcement/batch" && method === "POST") {
    const body = JSON.parse(String(init?.body ?? "{}")) as { repo_ids?: number[] };
    const ids = body.repo_ids ?? [];
    return Promise.resolve(json({
      results: ids.map((id) => ({ repo_id: id, enforcement_state: "grug_managed" })),
    }));
  }
  if (/\/enforcement$/.test(path)) {
    return Promise.resolve(json({ repo_id: REPO_ID, enforcement_state: "grug_managed" }));
  }
  if (/\/activity$/.test(path)) {
    return Promise.resolve(json({ activity: [] }));
  }
  return Promise.resolve(json({ detail: `unmocked ${method} ${path}` }, 404));
}

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <Dashboard />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function openPersonas() {
  const rail = await screen.findByText("Personas", { selector: ".lbl" });
  fireEvent.click(rail.closest("button")!);
}

async function personaCard(name: string): Promise<HTMLElement> {
  const heading = await screen.findByRole("heading", { name });
  return heading.closest(".pcard") as HTMLElement;
}

function modeButton(card: HTMLElement, mode: string): HTMLButtonElement {
  return within(card).getByRole("button", { name: mode }) as HTMLButtonElement;
}

beforeEach(() => {
  configs = {
    [REPO_ID]: baseConfig(),
    [OTHER_REPO_ID]: baseConfig({ code_reviewer_blocking: false }),
  };
  puts = [];
  localStorage.clear();
  // A stale local click must not win over the API: the old panel read this.
  localStorage.setItem("grug_dash_v2", JSON.stringify({ personas: { elder: "off", guard: "off" } }));
  vi.stubGlobal("fetch", vi.fn(mockApi));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Personas panel (grug#1206)", () => {
  it("shows Elder's mode read from the selected repo's config, not localStorage", async () => {
    mount();
    await openPersonas();
    const elder = await personaCard("Elder");
    await waitFor(() => expect(modeButton(elder, "BLOCK").className).toContain("on"));
    expect(modeButton(elder, "OFF").className).not.toContain("on");
    // Guard is enabled and not blocking -> WARN.
    const guard = await personaCard("Guard");
    expect(modeButton(guard, "WARN").className).toContain("on");
  });

  it("issues the config PUT for the selected repo and reads the mode back after a reload", async () => {
    const first = mount();
    await openPersonas();
    const elder = await personaCard("Elder");
    await waitFor(() => expect(modeButton(elder, "BLOCK").className).toContain("on"));

    await act(async () => { fireEvent.click(modeButton(elder, "WARN")); });
    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].repoId).toBe(REPO_ID);
    expect(puts[0].body).toMatchObject({ code_reviewer_enabled: true, code_reviewer_blocking: false });
    // The other repo is untouched: the panel is per selected repo.
    expect(configs[OTHER_REPO_ID].code_reviewer_blocking).toBe(false);
    expect(configs[REPO_ID].code_reviewer_blocking).toBe(false);

    first.unmount();
    localStorage.setItem("grug_dash_v2", JSON.stringify({ personas: { elder: "block" } }));
    mount();
    await openPersonas();
    const elderAgain = await personaCard("Elder");
    await waitFor(() => expect(modeButton(elderAgain, "WARN").className).toContain("on"));
    expect(modeButton(elderAgain, "BLOCK").className).not.toContain("on");
  });

  it("switching the selected repo shows that repo's modes and writes to it", async () => {
    mount();
    await openPersonas();
    const select = (await screen.findByLabelText("Repository")) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: String(OTHER_REPO_ID) } });
    const elder = await personaCard("Elder");
    await waitFor(() => expect(modeButton(elder, "WARN").className).toContain("on"));

    await act(async () => { fireEvent.click(modeButton(elder, "OFF")); });
    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].repoId).toBe(OTHER_REPO_ID);
    expect(puts[0].body).toMatchObject({ code_reviewer_enabled: false });
  });

  it("renders a persona with no backend mode field as disabled, and never saves persona modes locally", async () => {
    mount();
    await openPersonas();
    const chief = await personaCard("Chief");
    const buttons = within(chief).queryAllByRole("button");
    expect(buttons.length).toBeGreaterThan(0);
    for (const b of buttons) expect((b as HTMLButtonElement).disabled).toBe(true);
    expect(within(chief).getByText(/not configurable yet/i)).toBeTruthy();

    fireEvent.click(buttons[0]);
    const elder = await personaCard("Elder");
    await waitFor(() => expect(modeButton(elder, "BLOCK").className).toContain("on"));
    await act(async () => { fireEvent.click(modeButton(elder, "WARN")); });
    await waitFor(() => expect(puts).toHaveLength(1));
    const stored = JSON.parse(localStorage.getItem("grug_dash_v2") ?? "{}");
    // The seeded stale value is left alone; no click wrote a persona mode.
    expect(stored.personas).toEqual({ elder: "off", guard: "off" });
  });
});

// grug#1482: the pulse comment-nudge persona (F-09) is default off per repo
// and had no dashboard control; the only write path was a hand-rolled API PUT.
describe("Repositories panel pulse nudge switch (grug#1482)", () => {
  async function nudgeSwitch(): Promise<HTMLElement> {
    return screen.findByTitle("Toggle the pulse comment nudge for acme/app");
  }

  it("shows the stored value and writes on and off through the config PUT", async () => {
    mount();
    const sw = await nudgeSwitch();
    expect(sw.getAttribute("aria-checked")).toBe("false");

    await act(async () => { fireEvent.click(sw); });
    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].repoId).toBe(REPO_ID);
    expect(puts[0].body).toMatchObject({ tpm_enabled: true, pulse_comment_nudge_enabled: true });
    await waitFor(async () => expect((await nudgeSwitch()).getAttribute("aria-checked")).toBe("true"));

    await act(async () => { fireEvent.click(await nudgeSwitch()); });
    await waitFor(() => expect(puts).toHaveLength(2));
    expect(puts[1].body).toMatchObject({ pulse_comment_nudge_enabled: false });
    expect(configs[REPO_ID].pulse_comment_nudge_enabled).toBe(false);
    // The other repo's stored flag is untouched.
    expect(configs[OTHER_REPO_ID].pulse_comment_nudge_enabled).toBe(false);
  });

  it("reads an enabled flag back after a reload", async () => {
    configs[REPO_ID] = baseConfig({ pulse_comment_nudge_enabled: true });
    const first = mount();
    expect((await nudgeSwitch()).getAttribute("aria-checked")).toBe("true");
    first.unmount();
    mount();
    expect((await nudgeSwitch()).getAttribute("aria-checked")).toBe("true");
  });
});

describe("Activity panel lazy fetch", () => {
  it("defers the activity request until the Activity tab is opened", async () => {
    mount();
    await screen.findByTitle("Toggle the pulse comment nudge for acme/app");

    const fetchMock = vi.mocked(fetch);
    const activityCalls = () =>
      fetchMock.mock.calls.filter(([input]) => String(input).includes("/activity"));

    expect(activityCalls()).toHaveLength(0);

    const rail = await screen.findByText("Activity", { selector: ".lbl" });
    fireEvent.click(rail.closest("button")!);
    await waitFor(() => expect(activityCalls()).toHaveLength(1));
  });
});

describe("Accessible button-based controls (WCAG 2.1.1 / 4.1.2)", () => {
  it("renders header panel switchers and sign-out as native buttons with aria-current", async () => {
    mount();
    const signOutBtn = await screen.findByRole("button", { name: "Sign out" });
    const header = screen.getByRole("banner");
    const nav = within(header).getByRole("navigation", { name: "Primary" });

    const dashBtn = within(nav).getByRole("button", { name: "Dashboard" });
    const actBtn = within(nav).getByRole("button", { name: "Activity" });

    expect(dashBtn.getAttribute("type")).toBe("button");
    expect(dashBtn.getAttribute("aria-current")).toBe("page");
    expect(actBtn.getAttribute("aria-current")).toBeNull();
    expect(signOutBtn.getAttribute("type")).toBe("button");

    fireEvent.click(actBtn);
    expect(actBtn.getAttribute("aria-current")).toBe("page");
    expect(dashBtn.getAttribute("aria-current")).toBeNull();
  });

  it("renders repository, notification, and disabled account switches as native button switches", async () => {
    mount();
    const guardSwitch = await screen.findByRole("switch", { name: "Toggle Guard for acme/app" });
    expect(guardSwitch.tagName).toBe("BUTTON");
    expect(guardSwitch.getAttribute("aria-checked")).toBe("true");

    const mainSwitch = screen.getByRole("switch", { name: "Toggle Grug guard for acme/app" });
    expect(mainSwitch.tagName).toBe("BUTTON");

    const notifRail = await screen.findByText("Notifications", { selector: ".lbl" });
    fireEvent.click(notifRail.closest("button")!);
    // NotificationsPanel switches are named by their visible FormField heading via aria-labelledby (WCAG ARIA16).
    const emailSwitch = screen.getByRole("switch", { name: "Email on block" });
    expect(emailSwitch.tagName).toBe("BUTTON");
    expect(emailSwitch.getAttribute("aria-checked")).toBe("true");
    expect(emailSwitch.getAttribute("aria-labelledby")).toBeTruthy();
    expect(emailSwitch.getAttribute("aria-describedby")).toBeTruthy();
    fireEvent.click(emailSwitch);
    expect(emailSwitch.getAttribute("aria-checked")).toBe("false");

    const accountRail = await screen.findByText("Account & org", { selector: ".lbl" });
    fireEvent.click(accountRail.closest("button")!);
    const pauseAllSwitch = screen.getByRole("switch", { name: "Pause all personas" }) as HTMLButtonElement;
    expect(pauseAllSwitch.tagName).toBe("BUTTON");
    expect(pauseAllSwitch.disabled).toBe(true);
    expect(pauseAllSwitch.getAttribute("aria-checked")).toBe("false");
    expect(pauseAllSwitch.getAttribute("aria-labelledby")).toBeTruthy();
    expect(pauseAllSwitch.getAttribute("aria-describedby")).toBeTruthy();
  });

  // WCAG 2.2 SC 4.1.2 / 1.3.1 / 3.3.2: verify every form input, select, and switch
  // across Dashboard panels exposes a programmatic accessible name.
  it("exposes programmatic accessible names for repository search, mood sticker, BYO key, and all notification switches", async () => {
    mount();

    // ReposPanel: sr-only label paired with search input (Technique H44).
    const searchInput = (await screen.findByLabelText("Search repositories")) as HTMLInputElement;
    expect(searchInput.tagName).toBe("INPUT");
    const searchLabel = document.querySelector(`label[for="${searchInput.id}"]`);
    expect(searchLabel?.className).toContain("sr-only");
    fireEvent.change(searchInput, { target: { value: "acme/lib" } });
    expect(screen.queryByRole("switch", { name: "Toggle Guard for acme/app" })).toBeNull();
    expect(screen.getByRole("switch", { name: "Toggle Guard for acme/lib" })).toBeTruthy();
    fireEvent.change(searchInput, { target: { value: "" } });

    // All 6 RepoRow switches for acme/app expose repo-scoped accessible names (Technique ARIA14 / G131).
    for (const name of [
      "Toggle Guard for acme/app",
      "Toggle Grug guard for acme/app",
      "Toggle dependency watch for acme/app",
      "Toggle reopen watch for acme/app",
      "Toggle guard hygiene watch for acme/app",
      "Toggle pulse comment nudge for acme/app",
    ]) {
      expect(screen.getByRole("switch", { name })).toBeTruthy();
    }

    // PersonasPanel: existing Repository <select> label remains intact.
    await openPersonas();
    expect(screen.getByRole("combobox", { name: "Repository" })).toBeTruthy();

    // AppearancePanel: Mood sticker input associated via FormField <label htmlFor> and aria-describedby.
    const appearanceRail = await screen.findByText("Appearance", { selector: ".lbl" });
    fireEvent.click(appearanceRail.closest("button")!);
    const moodInput = screen.getByLabelText("Mood sticker") as HTMLInputElement;
    expect(moodInput.tagName).toBe("INPUT");
    expect(moodInput.getAttribute("aria-describedby")).toBeTruthy();

    // NotificationsPanel: every channel in NOTIF exposes its visible heading and description.
    const notifRail = await screen.findByText("Notifications", { selector: ".lbl" });
    fireEvent.click(notifRail.closest("button")!);
    for (const channel of NOTIF) {
      const sw = screen.getByRole("switch", { name: channel.name });
      const descId = sw.getAttribute("aria-describedby");
      expect(descId).toBeTruthy();
      expect(document.getElementById(descId!)?.textContent).toBe(channel.desc);
    }

    // AccountPanel: BYO model key password input associated via FormField <label htmlFor> and aria-describedby.
    const accountRail = await screen.findByText("Account & org", { selector: ".lbl" });
    fireEvent.click(accountRail.closest("button")!);
    const keyInput = screen.getByLabelText("BYO model key") as HTMLInputElement;
    expect(keyInput.tagName).toBe("INPUT");
    expect(keyInput.type).toBe("password");
    expect(keyInput.disabled).toBe(true);
    expect(keyInput.getAttribute("aria-describedby")).toBeTruthy();
  });

  it("supports WAI-ARIA radio group keyboard navigation across skin cards in AppearancePanel", async () => {
    mount();
    const appearanceRail = await screen.findByText("Appearance", { selector: ".lbl" });
    fireEvent.click(appearanceRail.closest("button")!);

    const group = screen.getByRole("radiogroup", { name: "Active skin" });
    const radios = within(group).getAllByRole("radio");
    expect(radios).toHaveLength(SKINS.length);

    const lastIdx = SKINS.length - 1;
    const expectRovingState = (selectedIdx: number, checkFocus: boolean) => {
      radios.forEach((radio, idx) => {
        expect(radio.getAttribute("aria-checked")).toBe(String(idx === selectedIdx));
        expect(radio.tabIndex).toBe(idx === selectedIdx ? 0 : -1);
      });
      if (checkFocus) {
        expect(document.activeElement).toBe(radios[selectedIdx]);
      }
    };

    expectRovingState(0, false);

    radios[0].focus();
    fireEvent.keyDown(radios[0], { key: "ArrowRight" });
    expectRovingState(1, true);

    fireEvent.keyDown(radios[1], { key: "ArrowLeft" });
    expectRovingState(0, true);

    // Wrap-around from first to last on ArrowLeft.
    fireEvent.keyDown(radios[0], { key: "ArrowLeft" });
    expectRovingState(lastIdx, true);

    // Wrap-around from last to first on ArrowRight.
    fireEvent.keyDown(radios[lastIdx], { key: "ArrowRight" });
    expectRovingState(0, true);

    fireEvent.keyDown(radios[0], { key: "End" });
    expectRovingState(lastIdx, true);

    fireEvent.keyDown(radios[lastIdx], { key: "Home" });
    expectRovingState(0, true);
  });
});

// WCAG 2.2 SC 4.1.3 (Status Messages, Techniques ARIA22 / ARIA19 / G199):
// toasts must use a pre-mounted polite live region, and async loading/empty/
// paused/fixing/error notices must expose role="status" or role="alert".
describe("ARIA live regions for toasts and status messages (WCAG 2.2 SC 4.1.3)", () => {
  function panelSection(heading: RegExp): HTMLElement {
    return screen.getByRole("heading", { name: heading }).closest("section.panel") as HTMLElement;
  }

  it("mounts the toast live region initially, re-announces identical messages, clears after 1700ms, and cleans up on unmount", async () => {
    const view = mount();
    const guardSwitch = await screen.findByRole("switch", { name: "Toggle Grug guard for acme/app" });

    // ARIA22 / G199: toast container is pre-mounted with live region attributes before any toast fires.
    const toastEl = document.querySelector(".toast") as HTMLElement;
    expect(toastEl).not.toBeNull();
    expect(toastEl.getAttribute("role")).toBe("status");
    expect(toastEl.getAttribute("aria-live")).toBe("polite");
    expect(toastEl.getAttribute("aria-atomic")).toBe("true");
    expect(toastEl.classList.contains("show")).toBe(false);
    expect(toastEl.textContent).toBe("");

    vi.useFakeTimers();
    try {
      fireEvent.click(guardSwitch);
      expect(toastEl.classList.contains("show")).toBe(true);
      expect(toastEl.textContent).toContain("app");
      const firstSpan = toastEl.querySelector("span");
      const firstMessage = toastEl.textContent;
      expect(firstSpan).not.toBeNull();

      // Still visible before 1700ms elapses.
      act(() => { vi.advanceTimersByTime(1000); });
      expect(toastEl.classList.contains("show")).toBe(true);

      // Repeated identical fireToast replaces the keyed inner span and resets the 1700ms timer.
      fireEvent.click(guardSwitch);
      const secondSpan = toastEl.querySelector("span");
      expect(secondSpan).not.toBeNull();
      expect(secondSpan).not.toBe(firstSpan);
      expect(toastEl.textContent).toBe(firstMessage);

      // 1000ms after the second call (2000ms after the first), the toast is still visible.
      act(() => { vi.advanceTimersByTime(1000); });
      expect(toastEl.classList.contains("show")).toBe(true);

      // After the full 1700ms from the second call, the toast hides while the live region stays mounted.
      act(() => { vi.advanceTimersByTime(700); });
      expect(toastEl.classList.contains("show")).toBe(false);
      expect(toastEl.textContent).toBe("");
      expect(document.body.contains(toastEl)).toBe(true);

      // Unmounting while a toast timer is pending clears the timeout cleanly.
      fireEvent.click(guardSwitch);
      expect(toastEl.classList.contains("show")).toBe(true);
      view.unmount();
      act(() => { vi.advanceTimersByTime(2000); });
    } finally {
      vi.useRealTimers();
    }
  });

  it("escapes dynamic HTML in toast messages while keeping plain repo names intact", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        if (path === "/api/v1/installations/1/repos") {
          return Promise.resolve(json({
            repos: [
              { repo_id: REPO_ID, full_name: "acme/plain-repo", private: false, default_branch: "main", config: configs[REPO_ID] },
              { repo_id: OTHER_REPO_ID, full_name: "acme/<img alt=x>", private: false, default_branch: "main", config: configs[OTHER_REPO_ID] },
            ],
          }));
        }
        return mockApi(input, init);
      }),
    );

    mount();
    const toastEl = (await screen.findByRole("switch", { name: "Toggle Grug guard for acme/plain-repo" }))
      .closest(".grug-dash")!
      .querySelector(".toast") as HTMLElement;

    fireEvent.click(screen.getByRole("switch", { name: "Toggle Grug guard for acme/plain-repo" }));
    expect(toastEl.textContent).toContain("plain-repo");

    fireEvent.click(screen.getByRole("switch", { name: "Toggle Grug guard for acme/<img alt=x>" }));
    expect(toastEl.querySelector("img")).toBeNull();
    expect(toastEl.textContent).toContain("<img alt=x>");
  });

  it("exposes role='status' for loading, empty, and paused states in ReposPanel and PersonasPanel", async () => {
    let resolveRepos!: (res: Response) => void;
    const deferredRepos = new Promise<Response>((resolve) => { resolveRepos = resolve; });

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        if (path === "/api/v1/installations/1/repos") {
          return deferredRepos;
        }
        return mockApi(input, init);
      }),
    );

    const first = mount();
    await screen.findByRole("heading", { name: /Repositories/i });

    const reposPanel = panelSection(/Repositories/i);
    await waitFor(() => {
      expect(within(reposPanel).getByRole("status").textContent).toContain("loading repos");
    });

    await openPersonas();
    const personasPanel = panelSection(/Many Grugs/i);
    await waitFor(() => {
      expect(within(personasPanel).getByRole("status").textContent).toContain("loading repos");
    });

    // Empty install list -> both panels expose role="status" empty notices.
    resolveRepos(json({ repos: [] }));
    await waitFor(() => {
      expect(within(personasPanel).getByRole("status").textContent).toContain("No repo installed");
    });

    const reposRail = screen.getByText("Repositories", { selector: ".lbl" });
    fireEvent.click(reposRail.closest("button")!);
    const reposPanelAfter = panelSection(/Repositories/i);
    await waitFor(() => {
      expect(within(reposPanelAfter).getByRole("status").textContent).toContain("No repo match");
    });

    first.unmount();

    // Paused repo -> PersonasPanel exposes role="status" paused notice, and unmatched search in ReposPanel exposes role="status".
    configs[REPO_ID] = baseConfig({ tpm_enabled: false });
    vi.stubGlobal("fetch", vi.fn(mockApi));
    mount();
    await screen.findByRole("switch", { name: "Toggle Grug guard for acme/app" });

    const reposPanel2 = panelSection(/Repositories/i);
    const searchInput = screen.getByLabelText("Search repositories");
    fireEvent.change(searchInput, { target: { value: "does-not-exist" } });
    expect(within(reposPanel2).getByRole("status").textContent).toContain("No repo match");

    await openPersonas();
    const personasPanel2 = panelSection(/Many Grugs/i);
    expect(within(personasPanel2).getByRole("status").textContent).toContain("PAUSED");
  });

  it("exposes role='alert' when repository loading fails in ReposPanel and PersonasPanel", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        if (path === "/api/v1/installations/1/repos") {
          return Promise.resolve(json({ detail: "boom" }, 500));
        }
        return mockApi(input, init);
      }),
    );

    mount();
    await screen.findByRole("heading", { name: /Repositories/i });

    const reposPanel = panelSection(/Repositories/i);
    await waitFor(() => {
      expect(within(reposPanel).getByRole("alert").textContent).toContain("failed to load repos");
    });

    await openPersonas();
    const personasPanel = panelSection(/Many Grugs/i);
    await waitFor(() => {
      expect(within(personasPanel).getByRole("alert").textContent).toContain("failed to load repos");
    });
  });

  it("exposes role='status' while fixing enforcement and role='alert' when fix fails in RepoRow", async () => {
    let resolveFix!: (res: Response) => void;
    const deferredFix = new Promise<Response>((resolve) => { resolveFix = resolve; });

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        const method = (init?.method ?? "GET").toUpperCase();
        if (path === "/api/v1/installations/1/enforcement/batch" && method === "POST") {
          const body = JSON.parse(String(init?.body ?? "{}")) as { repo_ids?: number[] };
          const ids = body.repo_ids ?? [];
          return Promise.resolve(json({
            results: ids.map((id) => ({
              repo_id: id,
              enforcement_state: id === REPO_ID ? "none" : "grug_managed",
            })),
          }));
        }
        if (path === `/api/v1/installations/1/repos/${REPO_ID}/enforcement` && method === "POST") {
          return deferredFix;
        }
        return mockApi(input, init);
      }),
    );

    mount();
    const fixBtn = await screen.findByRole("button", { name: "fix" });
    const row = fixBtn.closest(".repo") as HTMLElement;

    fireEvent.click(fixBtn);
    await waitFor(() => {
      expect(within(row).getByRole("status").textContent).toContain("fixing");
    });

    resolveFix(json({ detail: "ruleset denied" }, 500));
    await waitFor(() => {
      expect(within(row).getByRole("alert").textContent).toContain("fix failed");
    });
  });

  it("exposes role='status' for loading/empty states and role='alert' for errors in ActivityPanel", async () => {
    let resolveActivity!: (res: Response) => void;
    const deferredActivity = new Promise<Response>((resolve) => { resolveActivity = resolve; });

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        if (path === "/api/v1/installations/1/activity") {
          return deferredActivity;
        }
        return mockApi(input, init);
      }),
    );

    const first = mount();
    const actRail = await screen.findByText("Activity", { selector: ".lbl" });
    fireEvent.click(actRail.closest("button")!);

    const actPanel = panelSection(/What Grug/i);
    await waitFor(() => {
      expect(within(actPanel).getByRole("status").textContent).toContain("loading");
    });

    resolveActivity(json({ activity: [] }));
    await waitFor(() => {
      expect(within(actPanel).getByRole("status").textContent).toContain("No runs yet");
    });

    first.unmount();

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        if (path === "/api/v1/installations/1/activity") {
          return Promise.resolve(json({ detail: "activity down" }, 500));
        }
        return mockApi(input, init);
      }),
    );

    mount();
    const actRail2 = await screen.findByText("Activity", { selector: ".lbl" });
    fireEvent.click(actRail2.closest("button")!);

    const actPanel2 = panelSection(/What Grug/i);
    await waitFor(() => {
      expect(within(actPanel2).getByRole("alert").textContent).toContain("failed to load activity");
    });
  });

  // WCAG 2.2 SC 2.2.2 (Pause, Stop, Hide; Techniques G4, G186) and SC 2.5.8:
  // Dashboard ticker exposes accessible Pause/Play and Dismiss controls with
  // localStorage persistence under grug_tape_paused and grug_tape_dismissed.
  it("renders accessible Pause/Play and Dismiss controls on the dashboard ticker", async () => {
    mount();

    const pauseBtn = await screen.findByRole("button", { name: "Pause scrolling ticker" });
    expect(pauseBtn.getAttribute("aria-pressed")).toBe("false");

    const dismissBtn = screen.getByRole("button", { name: "Dismiss announcement ticker" });
    expect(dismissBtn.tagName).toBe("BUTTON");
    expect(dismissBtn.getAttribute("type")).toBe("button");

    fireEvent.click(pauseBtn);
    expect(pauseBtn.getAttribute("aria-pressed")).toBe("true");
    expect(pauseBtn.getAttribute("aria-label")).toBe("Play scrolling ticker");
    expect(localStorage.getItem("grug_tape_paused")).toBe("1");
    expect(document.querySelector(".tape")?.classList.contains("paused")).toBe(true);

    fireEvent.click(dismissBtn);
    expect(document.querySelector(".tape")).toBeNull();
    expect(localStorage.getItem("grug_tape_dismissed")).toBe("1");
  });
});

// WCAG 2.2 SC 2.4.1 (Bypass Blocks), SC 2.4.2 (Page Titled / G88), and
// SC 1.3.1 (Info and Relationships / ARIA11 / ARIA13): Dashboard renders
// inside PageShell during loading and loaded states with one <main>, labeled
// navigation/complementary landmarks, and panel-aware document.title.
describe("Dashboard PageShell landmarks and dynamic document.title (WCAG 2.2 SC 2.4.1 / 2.4.2 / 1.3.1)", () => {
  it("keeps PageShell landmarks, skip link, and document.title rendered while me.isLoading", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => {})));

    mount();

    expect(document.title).toBe("Dashboard - Grug");
    expect(screen.getByRole("link", { name: "Skip to main content" }).getAttribute("href")).toBe("#main-content");
    expect(screen.getByRole("banner")).toBeTruthy();
    expect(screen.getByRole("navigation", { name: "Primary" })).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "Troubleshooting" }).getAttribute("href"),
    ).toBe("https://github.com/quadseven/grug/blob/HEAD/docs/TROUBLESHOOTING.md");
    const mains = screen.getAllByRole("main");
    expect(mains).toHaveLength(1);
    expect(mains[0].id).toBe("main-content");
    expect(within(mains[0]).getByRole("status").textContent).toContain("loading");
    expect(screen.getByRole("contentinfo")).toBeTruthy();
  });

  it("renders a single main landmark, labeled rail landmarks, and updates document.title on panel switch", async () => {
    mount();
    await screen.findByRole("heading", { level: 1 });

    expect(document.title).toBe("Dashboard - Grug");
    expect(screen.getByRole("link", { name: "Skip to main content" }).getAttribute("href")).toBe("#main-content");
    expect(screen.getByRole("region", { name: "Announcements" })).toBeTruthy();
    expect(screen.getByRole("navigation", { name: "Primary" })).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "Troubleshooting" }).getAttribute("href"),
    ).toBe("https://github.com/quadseven/grug/blob/HEAD/docs/TROUBLESHOOTING.md");

    const mains = screen.getAllByRole("main");
    expect(mains).toHaveLength(1);
    expect(mains[0].id).toBe("main-content");
    expect(mains[0].getAttribute("tabindex")).toBe("-1");
    expect(mains[0].querySelector(".pagehead")).not.toBeNull();
    expect(mains[0].querySelector(".statstrip")).not.toBeNull();
    expect(mains[0].querySelector(".layout")).not.toBeNull();
    expect(mains[0].querySelector("main")).toBeNull();

    const railAside = within(mains[0]).getByRole("complementary", { name: "Dashboard sections" });
    expect(within(railAside).getByRole("navigation", { name: "Dashboard sections" })).toBeTruthy();

    const footer = screen.getByRole("contentinfo");
    expect(within(footer).getByRole("link", { name: "Privacy" }).getAttribute("href")).toBe("/privacy");
    expect(within(footer).getByRole("link", { name: "Terms" }).getAttribute("href")).toBe("/terms");

    await openPersonas();
    expect(document.title).toBe("Personas - Dashboard - Grug");

    const actRail = screen.getByText("Activity", { selector: ".lbl" });
    fireEvent.click(actRail.closest("button")!);
    expect(document.title).toBe("Activity - Dashboard - Grug");

    const reposRail = screen.getByText("Repositories", { selector: ".lbl" });
    fireEvent.click(reposRail.closest("button")!);
    expect(document.title).toBe("Dashboard - Grug");
  });
});

// Conditional panel mounting and WebP thumbnails: initial /dashboard render
// mounts only ReposPanel and loads only the single navbar WebP thumbnail,
// deferring PersonasPanel and AppearancePanel images until their tabs open.
describe("Conditional panel mounting and WebP thumbnails", () => {
  it("mounts only ReposPanel initially and defers PersonasPanel and AppearancePanel images until tab click", async () => {
    const { container } = mount();
    await screen.findByRole("heading", { name: /Repositories/i });

    // Only the active ReposPanel is mounted; hidden panels are absent from the DOM.
    const initialPanels = container.querySelectorAll("section.panel");
    expect(initialPanels).toHaveLength(1);
    expect(screen.queryByRole("heading", { name: /Many Grugs/i })).toBeNull();
    expect(screen.queryByRole("heading", { name: /How Grug/i })).toBeNull();

    // Only the two navbar <img> elements (brand mark + user chip) exist on initial render,
    // both pointing to the single shared WebP thumbnail with async decoding.
    const initialImgs = Array.from(container.querySelectorAll("img"));
    expect(initialImgs).toHaveLength(2);
    for (const img of initialImgs) {
      expect(img.getAttribute("src")).toBe("/assets/thumb/grug-angry.webp");
      expect(img.getAttribute("decoding")).toBe("async");
    }

    // Opening Personas mounts PersonasPanel (unmounting ReposPanel) with lazy WebP portraits.
    await openPersonas();
    expect(container.querySelectorAll("section.panel")).toHaveLength(1);
    expect(screen.queryByRole("heading", { name: /Repositories/i })).toBeNull();
    const personaImgs = Array.from(container.querySelectorAll("section.panel .portrait img"));
    expect(personaImgs.length).toBeGreaterThan(0);
    for (const img of personaImgs) {
      expect(img.getAttribute("src")).toMatch(/^\/assets\/thumb\/[a-z0-9_-]+\.webp$/);
      expect(img.getAttribute("loading")).toBe("lazy");
      expect(img.getAttribute("decoding")).toBe("async");
    }

    // Opening Appearance mounts AppearancePanel with lazy WebP skin thumbnails.
    const appearanceRail = screen.getByText("Appearance", { selector: ".lbl" });
    fireEvent.click(appearanceRail.closest("button")!);
    expect(container.querySelectorAll("section.panel")).toHaveLength(1);
    expect(screen.queryByRole("heading", { name: /Many Grugs/i })).toBeNull();
    const skinImgs = Array.from(container.querySelectorAll("section.panel .skin .art img"));
    expect(skinImgs).toHaveLength(SKINS.length);
    for (const img of skinImgs) {
      expect(img.getAttribute("src")).toMatch(/^\/assets\/thumb\/[a-z0-9_-]+\.webp$/);
      expect(img.getAttribute("loading")).toBe("lazy");
      expect(img.getAttribute("decoding")).toBe("async");
    }
  });
});

describe("Canonical persona labels, badge count, and Teller copy", () => {
  it("derives the Personas badge from PERSONAS.length (9), renders canonical persona names, and shows accurate Teller copy", async () => {
    mount();
    const personasLabel = await screen.findByText("Personas", { selector: ".lbl" });
    const personasBtn = personasLabel.closest("button")!;
    expect(within(personasBtn).getByText("9")).toBeTruthy();

    fireEvent.click(personasBtn);

    for (const canonical of ["Smasher", "Guard", "Elder", "Chief", "Teller", "Totem", "Drum", "Haunt", "Drum Nudge"]) {
      expect(await personaCard(canonical)).toBeTruthy();
    }
    for (const stale of ["Warder", "Pulse", "Sentinel", "Pulse Nudge"]) {
      expect(screen.queryByRole("heading", { name: stale })).toBeNull();
    }

    const teller = await personaCard("Teller");
    expect(teller.textContent).toContain("Hunt Board");
    expect(teller.textContent).toContain("Check-run summary");
    expect(teller.textContent).not.toMatch(/mermaid/i);
    expect(teller.textContent).not.toMatch(/comment-only/i);
  });

  it("maps both canonical and legacy persona keys in Activity rows to canonical display labels", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        if (path === "/api/v1/installations/1/activity") {
          return Promise.resolve(json({
            activity: [
              { repo: "acme/app", pr_number: 1, head_sha: "abc1234", persona: "warder", verdict: "pass", summary: "ok", created_at: "2026-01-01T00:00:00Z" },
              { repo: "acme/app", pr_number: 2, head_sha: "def5678", persona: "pulse", verdict: "pass", summary: "ok", created_at: "2026-01-01T00:00:00Z" },
              { repo: "acme/app", pr_number: 3, head_sha: "9876543", persona: "sentinel", verdict: "warn", summary: "ok", created_at: "2026-01-01T00:00:00Z" },
              { repo: "acme/app", pr_number: 4, head_sha: "fedcba9", persona: "pulse_comment_nudge", verdict: "pass", summary: "ok", created_at: "2026-01-01T00:00:00Z" },
            ],
          }));
        }
        return mockApi(input, init);
      }),
    );

    mount();
    const actRail = await screen.findByText("Activity", { selector: ".lbl" });
    fireEvent.click(actRail.closest("button")!);

    expect(await screen.findByText("Totem")).toBeTruthy();
    expect(screen.getByText("Drum")).toBeTruthy();
    expect(screen.getByText("Haunt")).toBeTruthy();
    expect(screen.getByText("Drum Nudge")).toBeTruthy();
  });
});

describe("Batch enforcement loading in ReposPanel (#1462)", () => {
  function makeRepos(count: number) {
    return Array.from({ length: count }, (_, idx) => ({
      repo_id: idx + 1,
      full_name: `acme/repo-${idx + 1}`,
      private: false,
      default_branch: "main",
      config: baseConfig({ tpm_enabled: true }),
    }));
  }

  it("issues a single POST /enforcement/batch request for 50 guarded repos and zero per-row GETs", async () => {
    const fiftyRepos = makeRepos(50);
    const batchPayloads: number[][] = [];
    const perRowGets: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        const method = (init?.method ?? "GET").toUpperCase();
        if (path === "/api/v1/installations/1/repos") {
          return Promise.resolve(json({ repos: fiftyRepos }));
        }
        if (path === "/api/v1/installations/1/enforcement/batch" && method === "POST") {
          const body = JSON.parse(String(init?.body ?? "{}")) as { repo_ids: number[] };
          batchPayloads.push(body.repo_ids);
          return Promise.resolve(json({
            results: body.repo_ids.map((id) => ({ repo_id: id, enforcement_state: "grug_managed" })),
          }));
        }
        if (/\/repos\/\d+\/enforcement$/.test(path) && method === "GET") {
          perRowGets.push(path);
          return Promise.resolve(json({ repo_id: 1, enforcement_state: "grug_managed" }));
        }
        return mockApi(input, init);
      }),
    );

    mount();
    const badges = await screen.findAllByText("ENFORCED");
    expect(badges).toHaveLength(50);
    expect(batchPayloads).toHaveLength(1);
    expect(batchPayloads[0]).toHaveLength(50);
    expect(perRowGets).toHaveLength(0);
  });

  it("chunks batch enforcement requests at 100 IDs for 150 guarded repos", async () => {
    const manyRepos = makeRepos(150);
    const batchPayloads: number[][] = [];
    const perRowGets: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        const method = (init?.method ?? "GET").toUpperCase();
        if (path === "/api/v1/installations/1/repos") {
          return Promise.resolve(json({ repos: manyRepos }));
        }
        if (path === "/api/v1/installations/1/enforcement/batch" && method === "POST") {
          const body = JSON.parse(String(init?.body ?? "{}")) as { repo_ids: number[] };
          batchPayloads.push(body.repo_ids);
          return Promise.resolve(json({
            results: body.repo_ids.map((id) => ({ repo_id: id, enforcement_state: "grug_managed" })),
          }));
        }
        if (/\/repos\/\d+\/enforcement$/.test(path) && method === "GET") {
          perRowGets.push(path);
        }
        return mockApi(input, init);
      }),
    );

    mount();
    const badges = await screen.findAllByText("ENFORCED");
    expect(badges).toHaveLength(150);
    expect(batchPayloads.map((chunk) => chunk.length).sort((a, b) => b - a)).toEqual([100, 50]);
    expect(perRowGets).toHaveLength(0);
  });

  it("renders all 5 EnforcementState badges and degraded unconfirmed badge with exact classes and tooltips", async () => {
    const sixRepos = [
      { repo_id: 1, full_name: "acme/r-managed", private: false, default_branch: "main", config: baseConfig() },
      { repo_id: 2, full_name: "acme/r-external", private: false, default_branch: "main", config: baseConfig() },
      { repo_id: 3, full_name: "acme/r-none", private: false, default_branch: "main", config: baseConfig() },
      { repo_id: 4, full_name: "acme/r-unknown", private: false, default_branch: "main", config: baseConfig() },
      { repo_id: 5, full_name: "acme/r-denied", private: false, default_branch: "main", config: baseConfig() },
      { repo_id: 6, full_name: "acme/r-degraded", private: false, default_branch: "main", config: baseConfig() },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        const method = (init?.method ?? "GET").toUpperCase();
        if (path === "/api/v1/installations/1/repos") {
          return Promise.resolve(json({ repos: sixRepos }));
        }
        if (path === "/api/v1/installations/1/enforcement/batch" && method === "POST") {
          return Promise.resolve(json({
            results: [
              { repo_id: 1, enforcement_state: "grug_managed" },
              { repo_id: 2, enforcement_state: "external" },
              { repo_id: 3, enforcement_state: "none" },
              { repo_id: 4, enforcement_state: "unknown" },
              { repo_id: 5, enforcement_state: "permission_denied" },
              { repo_id: 6, enforcement_state: "grug_managed", degraded: true },
            ],
          }));
        }
        return mockApi(input, init);
      }),
    );

    mount();
    const enforced = await screen.findByText("ENFORCED");
    expect(enforced.className).toBe("state live");
    expect(enforced.getAttribute("title")).toContain("Grug-managed ruleset");

    const external = screen.getByText("EXTERNAL");
    expect(external.className).toBe("state live");
    expect(external.getAttribute("title")).toContain("non-Grug ruleset");

    const none = screen.getByText("⚠ not enforced");
    expect(none.className).toBe("state warn");
    expect(none.getAttribute("title")).toContain("Click 'fix'");
    expect(screen.getByRole("button", { name: "fix" })).toBeTruthy();

    const unknown = screen.getByText("unknown");
    expect(unknown.className).toBe("state unknown");
    expect(unknown.getAttribute("title")).toContain("Couldn't reach GitHub");

    const denied = screen.getByText("no access");
    expect(denied.className).toBe("state warn");
    expect(denied.getAttribute("title")).toContain("administration access");

    const degraded = screen.getByText("unconfirmed");
    expect(degraded.className).toBe("state unknown");
    expect(degraded.getAttribute("title")).toContain("rate-limited");
  });

  it("invalidates batch enforcement after clicking fix and toggling tpm_enabled", async () => {
    let repoState: "none" | "grug_managed" = "none";
    let batchCalls = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(typeof input === "string" ? input : input.toString()).pathname;
        const method = (init?.method ?? "GET").toUpperCase();
        if (path === "/api/v1/installations/1/enforcement/batch" && method === "POST") {
          batchCalls++;
          const body = JSON.parse(String(init?.body ?? "{}")) as { repo_ids: number[] };
          return Promise.resolve(json({
            results: body.repo_ids.map((id) => ({
              repo_id: id,
              enforcement_state: id === REPO_ID ? repoState : "grug_managed",
            })),
          }));
        }
        if (path === `/api/v1/installations/1/repos/${REPO_ID}/enforcement` && method === "POST") {
          repoState = "grug_managed";
          return Promise.resolve(json({ repo_id: REPO_ID, enforcement_state: "grug_managed" }));
        }
        return mockApi(input, init);
      }),
    );

    mount();
    const fixBtn = await screen.findByRole("button", { name: "fix" });
    expect(batchCalls).toBe(1);

    await act(async () => { fireEvent.click(fixBtn); });
    await waitFor(() => expect(screen.queryByText("⚠ not enforced")).toBeNull());
    expect(batchCalls).toBeGreaterThanOrEqual(2);

    const guardSwitch = screen.getByRole("switch", { name: "Toggle Grug guard for acme/app" });
    const callsBeforeToggle = batchCalls;
    await act(async () => { fireEvent.click(guardSwitch); });
    await waitFor(() => expect(batchCalls).toBeGreaterThan(callsBeforeToggle));
  });
});

