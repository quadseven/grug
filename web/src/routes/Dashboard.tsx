import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Navigate, Link, useNavigate } from "react-router-dom";
import { useMe } from "../lib/me";
import { API_BASE } from "../lib/api";
import {
  useInstallations,
  useInstallRepos,
  useEnforcement,
  useFixEnforcement,
  useSetRepoConfig,
  useActivity,
  useRerun,
  useRerunAll,
  type Repo,
  type RepoConfig,
  type RepoConfigPatch,
} from "../lib/installations";
import { FormField } from "../components/FormField";
import { NavActionButton } from "../components/NavActionButton";
import { PageShell } from "../components/PageShell";
import { SignOutButton } from "../components/SignOutButton";
import { SkinRadioGroup } from "../components/SkinRadioGroup";
import { ToggleSwitch } from "../components/ToggleSwitch";
import "./dashboard-grug.css";

const DASHBOARD_TAPE_ITEMS = [
  "GRUG GUARD THIS REPO.",
  "GRUG WATCH EVERY PR.",
  "YOU TOGGLE. GRUG OBEY.",
  "NO YAML IN CAVE.",
  "GRUG REMEMBER SETTING.",
  "GRUG GUARD THIS REPO.",
  "GRUG WATCH EVERY PR.",
  "YOU TOGGLE. GRUG OBEY.",
  "NO YAML IN CAVE.",
  "GRUG REMEMBER SETTING.",
] as const;

// ── Grug Caveman Editorial dashboard (design bundle Dashboard.html). The
// Repositories panel is wired to the real API (installs / tpm toggle /
// enforcement / fix). The remaining panels are the design's interactive
// local-state mock until their backends exist (no fake "saved to server" —
// state persists to localStorage so the controls feel live).
//
// "NO LIES" rule (per the design chat): every DISPLAYED stat is real or an
// honest empty state — never a fabricated number. Where no backend exists
// yet (checks-today, now-blocking, usage/billing $, the Activity check-run
// feed) we render "—" / "no data yet", NOT the prototype's invented figures.
// The interactive localStorage toggles (skin/tone/notif) stay - they're
// browser-side settings, not fabricated readouts. Persona modes are NOT local:
// the Personas panel reads and writes the selected repo's real config
// (grug#1206), and a persona with no backend mode field renders disabled.

type Panel =
  | "repos" | "personas" | "appearance" | "usage" | "notifications" | "account" | "activity";

const PANELS: { id: Panel; idx: string; label: string; badge?: string }[] = [
  { id: "repos", idx: "01", label: "Repositories" },
  { id: "personas", idx: "02", label: "Personas", badge: "8" },
  { id: "appearance", idx: "03", label: "Appearance" },
  { id: "usage", idx: "04", label: "Usage & billing" },
  { id: "notifications", idx: "05", label: "Notifications" },
  { id: "account", idx: "06", label: "Account & org" },
  { id: "activity", idx: "07", label: "Activity" },
];

type PMode = "block" | "warn" | "off";

// The repo-config booleans that carry one persona's mode. OFF = enabled
// false; WARN = enabled and not blocking; BLOCK = enabled and blocking. A
// persona with no `blocking` flag can only be WARN or OFF.
type ModeFlag = keyof RepoConfigPatch & keyof RepoConfig;
interface PersonaFlags { enabled: ModeFlag; blocking?: ModeFlag }

interface PersonaDef {
  id: string; code: string; name: string; img: string; desc: string;
  meta: readonly string[];
  // `modes`: which of BLOCK/WARN/OFF the backend can honor for this persona.
  modes: readonly PMode[];
  // Where those modes live in the repo config. Absent on a persona that
  // lists modes = no backend field yet: the control renders disabled with
  // `unwired` as the note, never as a working-looking toggle.
  flags?: PersonaFlags;
  unwired?: string;
  // Comment-only or scheduled personas (no merge-gating check-run) list no
  // modes and render this informational chip instead.
  info?: string;
}

const PERSONAS: readonly PersonaDef[] = [
  { id: "smasher", code: "F-01", name: "Smasher", img: "/assets/thumb/grug_smasher.webp", desc: "Hunt bugs that hide. Mutate markings, run the tribe's own tests, name what still lives.", meta: ["mutation trial", "diff-scoped"], modes: ["warn", "off"], flags: { enabled: "smasher_enabled" } },
  { id: "guard", code: "F-02", name: "Guard", img: "/assets/thumb/grug_guard.webp", desc: "Watch the cave mouth. Secrets, sick deps, weak IaC, SAST. Evil shall not pass.", meta: ["SCA + secrets", "SAST on diff"], modes: ["block", "warn", "off"], flags: { enabled: "guard_enabled", blocking: "guard_blocking" } },
  { id: "elder", code: "F-03", name: "Elder", img: "/assets/thumb/grug_elder.webp", desc: "Read markings one line at a time. Name the bad omen before it bite. Lore + Omen fused.", meta: ["Cave review", "Markings Board"], modes: ["block", "warn", "off"], flags: { enabled: "code_reviewer_enabled", blocking: "code_reviewer_blocking" } },
  { id: "chief", code: "F-04", name: "Chief", img: "/assets/thumb/grug_chief.webp", desc: "Before the hunt, Chief ask: plan have name? meat counted? path home known?", meta: ["plan checks", "strict mode"], modes: ["block", "warn", "off"], unwired: "Mode not configurable yet. Chief runs while the repo is GUARDED (Repositories panel)." },
  { id: "teller", code: "F-05", name: "Teller", img: "/assets/thumb/grug_smile.webp", desc: "Tell the tale of the hunt before Elder judge. Walkthrough, map, effort chip.", meta: ["walkthrough", "mermaid"], modes: [], info: "comment-only" },
  { id: "warder", code: "F-06", name: "Warder", img: "/assets/thumb/grug_mystic.webp", desc: "Shaman at the gate. Changelog scroll, semver hint, ward bad release from tribe.", meta: ["release scroll", "SLO gate"], modes: ["block", "warn", "off"], flags: { enabled: "warder_enabled", blocking: "warder_gate_blocking" } },
  { id: "pulse", code: "F-07", name: "Pulse", img: "/assets/thumb/grug_mullet.webp", desc: "Walk the camp at night. Poke sleeping hunts Chief already blessed.", meta: ["stale nudge", "scheduled"], modes: [], info: "scheduled" },
  { id: "sentinel", code: "F-08", name: "Sentinel", img: "/assets/thumb/grug_guard.webp", desc: "Watch hunts that end wrong. Name markings left unanswered when PR close or merge.", meta: ["abandoned findings", "safety net"], modes: [], info: "comment-only" },
  { id: "pulse_comment_nudge", code: "F-09", name: "Pulse Nudge", img: "/assets/thumb/grug_mullet.webp", desc: "Whisper fixes into stale threads. One suggested-fix reply per unanswered review thread.", meta: ["thread nudge", "scheduled"], modes: [], info: "scheduled" },
];

// A persona's current mode, read from the repo's stored config.
function modeFromConfig(flags: PersonaFlags, cfg: RepoConfig): PMode {
  if (!cfg[flags.enabled]) return "off";
  return flags.blocking && cfg[flags.blocking] ? "block" : "warn";
}

// The sparse config write that puts a persona in `mode`. OFF leaves the
// blocking flag as stored, so turning the persona back on restores it.
function patchForMode(flags: PersonaFlags, mode: PMode): RepoConfigPatch {
  if (mode === "off") return { [flags.enabled]: false };
  const patch: RepoConfigPatch = { [flags.enabled]: true };
  if (flags.blocking) patch[flags.blocking] = mode === "block";
  return patch;
}

export const SKINS = [
  { id: "classic", cap: "Classic", img: "/assets/thumb/grug-angry.webp" },
  { id: "pro", cap: "Professional", img: "/assets/thumb/grug_professional.webp" },
  { id: "mullet", cap: "Mullet", img: "/assets/thumb/grug_mullet.webp" },
  { id: "smile", cap: "Smile", img: "/assets/thumb/grug_smile.webp" },
  { id: "byog", cap: "BYOG", img: "/assets/thumb/grug_byog.webp" },
];

export const NOTIF = [
  { id: "checkruns", name: "GitHub Check Runs", desc: "Post verdicts as Check Runs. The core gate — leave this on." },
  { id: "email", name: "Email on block", desc: "Mail you when a persona blocks one of your PRs." },
  { id: "slack", name: "Slack channel", desc: "Drop blocking findings into #grug. Connect workspace first." },
  { id: "stale", name: "Stale-PR pulse", desc: "Daily nudge for PRs sitting unreviewed more than 4 days." },
  { id: "weekly", name: "Weekly digest", desc: "Monday summary of what Grug crushed last week." },
];

const LS = "grug_dash_v2";

// HTML-escape any dynamic value before it flows into the toast / ascii
// innerHTML (repo names come from GitHub; `mood` is free user input). The
// surrounding markup is our own static, trusted HTML — only the interpolated
// values need escaping, which removes the XSS vector.
const esc = (s: string) =>
  s.replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c] as string
  ));

function loadLocal() {
  const def = {
    skin: "classic",
    tone: "caveman",
    mood: "GRUG.MOOD = ANGRY",
    cap: "50",
    notif: { checkruns: true, email: true, slack: false, stale: true, weekly: false } as Record<string, boolean>,
  };
  try {
    const s = JSON.parse(localStorage.getItem(LS) || "{}");
    // Only the keys this file still owns: an old blob's `personas` /
    // `pauseAll` (grug#1206) are ignored, and rewritten away on next save.
    return {
      skin: typeof s.skin === "string" ? s.skin : def.skin,
      tone: typeof s.tone === "string" ? s.tone : def.tone,
      mood: typeof s.mood === "string" ? s.mood : def.mood,
      cap: typeof s.cap === "string" ? s.cap : def.cap,
      notif: { ...def.notif, ...(s.notif || {}) },
    };
  } catch { return def; }
}

export function Dashboard() {
  const me = useMe();
  const installs = useInstallations();
  const [panel, setPanel] = useState<Panel>("repos");
  const [local, setLocalState] = useState<ReturnType<typeof loadLocal>>(loadLocal);
  const setLocal = (patch: Partial<ReturnType<typeof loadLocal>>) =>
    setLocalState((s: ReturnType<typeof loadLocal>) => { const next = { ...s, ...patch }; try { localStorage.setItem(LS, JSON.stringify(next)); } catch { /* ignore */ } return next; });

  const [toast, setToast] = useState<{ id: number; html: string } | null>(null);
  const toastId = useRef(0);
  const toastT = useRef<number | undefined>(undefined);
  const fireToast = (html: string) => {
    window.clearTimeout(toastT.current);
    toastId.current += 1;
    setToast({ id: toastId.current, html });
    toastT.current = window.setTimeout(() => setToast(null), 1700);
  };
  useEffect(() => () => window.clearTimeout(toastT.current), []);

  const [tapeDismissed, setTapeDismissed] = useState(() => {
    try {
      return localStorage.getItem("grug_tape_dismissed") === "1";
    } catch {
      return false;
    }
  });

  const activePanelLabel = PANELS.find((p) => p.id === panel)?.label;
  const pageTitle =
    panel === "repos" || !activePanelLabel
      ? "Dashboard - Grug"
      : `${activePanelLabel} - Dashboard - Grug`;

  if (me.isLoading) {
    return (
      <PageShell
        title="Dashboard - Grug"
        navItems={
          <>
            <a href="/">Home</a>
            <a href="https://github.com/quadseven/grug">Docs</a>
            <a href="https://github.com/quadseven/grug/blob/HEAD/docs/TROUBLESHOOTING.md">Troubleshooting</a>
          </>
        }
        footerNote="Grug remember your setting. Grug satisfied."
      >
        <div role="status" style={{ padding: "80px", textAlign: "center", fontFamily: "'JetBrains Mono',monospace", color: "var(--muted)" }}>loading…</div>
      </PageShell>
    );
  }
  if (!me.data?.authenticated) return <Navigate to="/signin" replace />;

  const installList = installs.data?.installations ?? [];
  const installId = installList[0]?.install_id;

  return (
    <PageShell
      title={pageTitle}
      tapeItems={tapeDismissed ? undefined : DASHBOARD_TAPE_ITEMS}
      onTapeDismiss={() => {
        setTapeDismissed(true);
        try {
          localStorage.setItem("grug_tape_dismissed", "1");
        } catch {
          /* ignore */
        }
      }}
      navItems={
        <>
          <NavActionButton active={panel !== "activity"} onClick={() => setPanel("repos")}>Dashboard</NavActionButton>
          <NavActionButton active={panel === "activity"} onClick={() => setPanel("activity")}>Activity</NavActionButton>
          {me.data.role === "admin" && <Link to="/admin">Admin</Link>}
          <a href="https://github.com/quadseven/grug">Docs</a>
          <a href="https://github.com/quadseven/grug/blob/HEAD/docs/TROUBLESHOOTING.md">Troubleshooting</a>
        </>
      }
      userChip={
        <div className="userchip">
          <div className="who"><b>@{me.data.login}</b><span>{me.data.role}</span></div>
          <span className="av"><img src="/assets/thumb/grug-angry.webp" alt="" decoding="async" /></span>
          <SignOutButton />
        </div>
      }
      footerNote="Grug remember your setting. Grug satisfied."
    >
      <div className="pagehead">
        <div>
          <span className="eyebrow"><span className="blob"></span>signed in · cave control</span>
          <h1>Grug <em>settings</em>.<br />You boss. Grug listen.</h1>
        </div>
        <p className="sub">// You land here after GitHub OAuth. Toggle personas, pick a skin, set the budget. <span className="ok">Grug remember everything</span> — no yaml, no save button.</p>
      </div>

      <StatStrip installId={installId} />

      <div className="layout">
        <aside className="rail" aria-label="Dashboard sections">
          <nav className="rail-nav" aria-label="Dashboard sections">
            {PANELS.map((p) => (
              <button key={p.id} className={panel === p.id ? "active" : ""} onClick={() => { setPanel(p.id); window.scrollTo({ top: 0 }); }}>
                <span className="idx">{p.idx}</span><span className="lbl">{p.label}</span>
                {p.badge && <span className="badge">{p.badge}</span>}
              </button>
            ))}
          </nav>
          {installList[0] && (
            <div className="rail-foot">
              <div className="plan">
                <span>{installList[0].account_type === "Organization" ? "ORG" : "USER"}</span>
                <b>{installList[0].account_login}</b>
              </div>
              <div className="muted">installed {new Date(installList[0].installed_at).toLocaleDateString()}</div>
            </div>
          )}
        </aside>

        <div className="main">
          {panel === "repos" && (
            <ReposPanel installId={installId} reposLoading={installs.isLoading} fireToast={fireToast} />
          )}
          {panel === "personas" && (
            <PersonasPanel installId={installId} fireToast={fireToast} />
          )}
          {panel === "appearance" && (
            <AppearancePanel local={local} setLocal={setLocal} fireToast={fireToast} />
          )}
          {panel === "usage" && <UsagePanel />}
          {panel === "notifications" && (
            <NotificationsPanel notif={local.notif} toggle={(id) => setLocal({ notif: { ...local.notif, [id]: !local.notif[id] } })} />
          )}
          {panel === "account" && (
            <AccountPanel me={{ login: me.data.login ?? "you", role: me.data.role ?? "user" }} />
          )}
          {panel === "activity" && <ActivityPanel installId={installId} />}
        </div>
      </div>

      <div
        className={`toast${toast ? " show" : ""}`}
        role="status"
        aria-live="polite"
        aria-atomic="true"
      >
        {toast && <span key={toast.id} dangerouslySetInnerHTML={{ __html: toast.html }} />}
      </div>
    </PageShell>
  );
}

function StatStrip({ installId }: { installId?: number }) {
  const repos = useInstallRepos(installId);
  const list = repos.data?.repos ?? [];
  const guarded = list.filter((r) => r.config.tpm_enabled).length;
  const reposReady = !repos.isLoading && !repos.isError && installId != null;
  // "no lies": only Repos-guarded has a real backend today. Active-personas,
  // checks-today and now-blocking have no real source yet, so they render an
  // honest em-dash (data unavailable) rather than a fabricated figure. Each is
  // wired as its backend lands (per-persona config, a usage counter, a
  // check-run history store).
  const NA = (
    <span className="v" title="Not wired yet — Grug not count this. Shows real number once the backend lands.">
      —
    </span>
  );
  return (
    <div className="statstrip">
      <div className="cell">
        <div className="k">Repos guarded</div>
        {reposReady
          ? <div className="v">{guarded}<small> / {list.length} installed</small></div>
          : NA}
      </div>
      <div className="cell"><div className="k">Personas active</div>{NA}</div>
      <div className="cell amber"><div className="k">Checks today</div>{NA}</div>
      <div className="cell ink"><div className="k">Now blocking</div>{NA}</div>
    </div>
  );
}

function ReposPanel({ installId, reposLoading, fireToast }: { installId?: number; reposLoading: boolean; fireToast: (h: string) => void }) {
  const repos = useInstallRepos(installId);
  const setConfig = useSetRepoConfig(installId ?? 0);
  const fixEnforcement = useFixEnforcement(installId ?? 0);
  const [q, setQ] = useState("");
  const searchId = useId();
  const list = repos.data?.repos ?? [];
  const filtered = useMemo(() => list.filter((r) => r.full_name.toLowerCase().includes(q.toLowerCase())), [list, q]);

  return (
    <section className="panel">
      <div className="panel-head">
        <h2>Repositories <em>Grug guard</em>.</h2>
        <p className="note">// Flip a repo on and Grug posts Check Runs on every PR. Off means Grug sleep.</p>
      </div>
      <div className="card">
        <div className="card-head">Installed repositories <span className="count">{list.length}</span></div>
        <div className="card-body">
          <div className="toolbar">
            <div className="search">
              <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><circle cx="11" cy="11" r="7" /><path d="M21 21l-4-4" /></svg>
              <label htmlFor={searchId} className="sr-only">Search repositories</label>
              <input id={searchId} value={q} onChange={(e) => setQ(e.target.value)} placeholder="search repos…" />
            </div>
            <a className="btn sm primary" href="https://github.com/apps/grug-tribe/installations/new">+ Add repository</a>
          </div>
          {(reposLoading || repos.isLoading) && <div role="status" className="mono" style={{ fontSize: 12, color: "var(--muted)", padding: 8 }}>loading repos…</div>}
          {repos.isError && <div role="alert" className="mono" style={{ fontSize: 12, color: "var(--tomato)", padding: 8 }}>failed to load repos</div>}
          {!repos.isLoading && filtered.map((r) => (
            <RepoRow key={r.repo_id} repo={r} installId={installId!}
              onToggle={(enabled) => { setConfig.mutate({ repo_id: r.repo_id, tpm_enabled: enabled }); const nm = esc(r.full_name.split("/")[1] ?? ""); fireToast(enabled ? `Grug now guard <span class="am">${nm}</span>.` : `Grug sleep on <span class="am">${nm}</span>.`); }}
              onGuardToggle={(enabled) => { setConfig.mutate({ repo_id: r.repo_id, tpm_enabled: r.config.tpm_enabled, guard_enabled: enabled }); const nm = esc(r.full_name.split("/")[1] ?? ""); fireToast(enabled ? `Guard watch <span class="am">${nm}</span>. Evil shall not pass.` : `Guard sleep on <span class="am">${nm}</span>.`); }}
              onDepWatchToggle={(enabled) => { setConfig.mutate({ repo_id: r.repo_id, tpm_enabled: r.config.tpm_enabled, dep_watch_enabled: enabled }); }}
              onReopenWatchToggle={(enabled) => { setConfig.mutate({ repo_id: r.repo_id, tpm_enabled: r.config.tpm_enabled, reopen_watch_enabled: enabled }); }}
              onGuardHygieneWatchToggle={(enabled) => { setConfig.mutate({ repo_id: r.repo_id, tpm_enabled: r.config.tpm_enabled, guard_hygiene_watch_enabled: enabled }); }}
              onPulseCommentNudgeToggle={(enabled) => { setConfig.mutate({ repo_id: r.repo_id, tpm_enabled: r.config.tpm_enabled, pulse_comment_nudge_enabled: enabled }); }}
              onAutofixToggle={(enabled) => { setConfig.mutate({ repo_id: r.repo_id, tpm_enabled: r.config.tpm_enabled, autofix_enabled: enabled }); }}
              onFix={() => fixEnforcement.mutate(r.repo_id)}
              fixPending={fixEnforcement.isPending && fixEnforcement.variables === r.repo_id}
              fixError={fixEnforcement.isError && fixEnforcement.variables === r.repo_id ? ((fixEnforcement.error as Error)?.message ?? "fix failed") : undefined}
            />
          ))}
          {!repos.isLoading && !repos.isError && filtered.length === 0 && (
            <div role="status" className="mono" style={{ fontSize: 12, color: "var(--muted)", padding: 8 }}>No repo match. Grug shrug.</div>
          )}
        </div>
      </div>
    </section>
  );
}

function RepoRow({ repo, installId, onToggle, onGuardToggle, onDepWatchToggle, onReopenWatchToggle, onGuardHygieneWatchToggle, onPulseCommentNudgeToggle, onAutofixToggle, onFix, fixPending, fixError }: {
  repo: Repo; installId: number; onToggle: (e: boolean) => void; onGuardToggle: (e: boolean) => void; onDepWatchToggle: (e: boolean) => void; onReopenWatchToggle: (e: boolean) => void; onGuardHygieneWatchToggle: (e: boolean) => void; onPulseCommentNudgeToggle: (e: boolean) => void; onAutofixToggle: (e: boolean) => void; onFix: () => void; fixPending: boolean; fixError?: string;
}) {
  const [owner, name] = repo.full_name.split("/");
  const on = repo.config.tpm_enabled;
  // Real backend flag (#483) - the roster tile stays cosmetic; THIS is
  // the per-repo truth ("no lies").
  const guardOn = repo.config.guard_enabled !== false;
  // Watch flags (#768) - default off when unset (backend stores null).
  const depWatchOn = repo.config.dep_watch_enabled === true;
  const reopenWatchOn = repo.config.reopen_watch_enabled === true;
  const guardHygieneWatchOn = repo.config.guard_hygiene_watch_enabled === true;
  // Pulse comment nudge (grug#1482) - default off per repo, like the watches.
  const pulseNudgeOn = repo.config.pulse_comment_nudge_enabled === true;
  const autofixOn = repo.config.autofix_enabled === true;
  const enforcement = useEnforcement(on ? installId : undefined, on ? repo.repo_id : undefined);
  const state = enforcement.data?.enforcement_state;
  const degraded = enforcement.data?.degraded === true;

  let enf: { cls: string; label: string; title: string } | null = null;
  if (on) {
    if (degraded && (state === "grug_managed" || state === "external")) enf = { cls: "unknown", label: "unconfirmed", title: "Last-known state — GitHub was rate-limited and couldn't confirm. Refresh to re-check." };
    else if (state === "grug_managed") enf = { cls: "live", label: "ENFORCED", title: "Chief's plan check is REQUIRED to merge - a Grug-managed ruleset blocks PRs that fail Grug - Chief." };
    else if (state === "external") enf = { cls: "live", label: "EXTERNAL", title: "The check is required by a non-Grug ruleset or branch protection." };
    else if (state === "none") enf = { cls: "warn", label: "⚠ not enforced", title: "Grug reviews PRs here, but its check is NOT required to merge - a failing PR can still be merged. Click 'fix' to make it required (blocking)." };
    else if (state === "unknown") enf = { cls: "unknown", label: "unknown", title: "Couldn't reach GitHub to determine enforcement. Refresh." };
    else if (state === "permission_denied") enf = { cls: "warn", label: "no access", title: "GitHub refused to show this repo's rulesets: the installation has not granted Grug administration access. Enforcement is unknown, not absent. Ask the installation owner to approve the pending permission in GitHub's App settings." };
  }

  return (
    <div className="repo">
      <div className="org">{(owner || "?").slice(0, 2).toUpperCase()}</div>
      <div className="name"><b>{name}</b><span>{owner}/ · {repo.private ? "private" : "public"}</span></div>
      {enf && <span className={`state ${enf.cls}`} title={enf.title}>{enf.label}</span>}
      {on && state === "none" && !fixPending && <button className="fixbtn" onClick={onFix} title="Create a branch ruleset that REQUIRES Grug's check to pass before a PR can merge.">fix</button>}
      {fixPending && <span role="status" className="state paused">fixing…</span>}
      {fixError && !fixPending && <span role="alert" className="fixerr" title={fixError}>⚠ fix failed</span>}
      <span className={`state ${guardOn ? "live" : "paused"}`} title={guardOn ? "GUARD ON: Guard watches the cave mouth (secrets, SAST, sick deps, IaC) on every PR." : "GUARD OFF: no Guard check-run on this repo's PRs."}>{guardOn ? "GUARD" : "GUARD OFF"}</span>
      <ToggleSwitch checked={guardOn} onChange={onGuardToggle} aria-label={`Toggle Guard for ${repo.full_name}`} title="Toggle the Guard (security) persona for this repo" />
      <span className={`state ${on ? "live" : "paused"}`} title={on ? "GUARDED: Grug watches this repo and posts a Check Run on every PR. Toggle off to silence Grug here." : "PAUSED: Grug is asleep on this repo. Toggle on to guard it."}>{on ? "GUARDED" : "PAUSED"}</span>
      <ToggleSwitch checked={on} onChange={onToggle} aria-label={`Toggle Grug guard for ${repo.full_name}`} />
      <span className={`state ${depWatchOn ? "live" : "paused"}`} title={depWatchOn ? "DEP WATCH ON: Grug watches for dependency updates." : "DEP WATCH OFF."}>{depWatchOn ? "DEP WATCH" : "DEP WATCH OFF"}</span>
      <ToggleSwitch checked={depWatchOn} onChange={onDepWatchToggle} aria-label={`Toggle dependency watch for ${repo.full_name}`} title="Toggle dependency watch for this repo" />
      <span className={`state ${reopenWatchOn ? "live" : "paused"}`} title={reopenWatchOn ? "REOPEN WATCH ON: Grug watches for reopened issues/PRs." : "REOPEN WATCH OFF."}>{reopenWatchOn ? "REOPEN WATCH" : "REOPEN WATCH OFF"}</span>
      <ToggleSwitch checked={reopenWatchOn} onChange={onReopenWatchToggle} aria-label={`Toggle reopen watch for ${repo.full_name}`} title="Toggle reopen watch for this repo" />
      <span className={`state ${guardHygieneWatchOn ? "live" : "paused"}`} title={guardHygieneWatchOn ? "GUARD HYGIENE WATCH ON." : "GUARD HYGIENE WATCH OFF."}>{guardHygieneWatchOn ? "HYGIENE WATCH" : "HYGIENE WATCH OFF"}</span>
      <ToggleSwitch checked={guardHygieneWatchOn} onChange={onGuardHygieneWatchToggle} aria-label={`Toggle guard hygiene watch for ${repo.full_name}`} title="Toggle guard hygiene watch for this repo" />
      <span className={`state ${pulseNudgeOn ? "live" : "paused"}`} title={pulseNudgeOn ? "PULSE NUDGE ON: Grug replies with a suggested fix on stale unanswered review threads." : "PULSE NUDGE OFF."}>{pulseNudgeOn ? "PULSE NUDGE" : "PULSE NUDGE OFF"}</span>
      <ToggleSwitch checked={pulseNudgeOn} onChange={onPulseCommentNudgeToggle} aria-label={`Toggle pulse comment nudge for ${repo.full_name}`} title={`Toggle the pulse comment nudge for ${repo.full_name}`} />
      <span className={`state ${autofixOn ? "live" : "paused"}`} title={autofixOn ? "AUTOFIX ON: /grug autofix can create a stacked pull request for unresolved Elder and Guard findings." : "AUTOFIX OFF: enable this repo setting before /grug autofix can run."}>{autofixOn ? "AUTOFIX" : "AUTOFIX OFF"}</span>
      <ToggleSwitch checked={autofixOn} onChange={onAutofixToggle} aria-label={`Toggle /grug autofix for ${repo.full_name}`} title={`Toggle /grug autofix for ${repo.full_name}`} />
    </div>
  );
}

function PersonasPanel({ installId, fireToast }: { installId?: number; fireToast: (h: string) => void }) {
  // grug#1206: modes are per repo (the backend setting is), so the panel
  // edits ONE selected repo - the same scope as the Repositories panel's
  // switches - and shows what that repo's stored config says.
  const repos = useInstallRepos(installId);
  const setConfig = useSetRepoConfig(installId ?? 0);
  const list = repos.data?.repos ?? [];
  const [selectedId, setSelectedId] = useState<number | undefined>(undefined);
  const repo = list.find((r) => r.repo_id === selectedId) ?? list[0];
  const [saving, setSaving] = useState<string | null>(null);

  const setMode = (p: PersonaDef, flags: PersonaFlags, mode: PMode) => {
    if (!repo) return;
    const nm = esc(repo.full_name.split("/")[1] ?? repo.full_name);
    setSaving(p.id);
    setConfig.mutate(
      { repo_id: repo.repo_id, tpm_enabled: repo.config.tpm_enabled, ...patchForMode(flags, mode) },
      {
        // Toast only once the API confirmed the save ("no lies").
        onSuccess: () => fireToast(`${esc(p.name.toUpperCase())} -> <span class="am">${mode.toUpperCase()}</span> on ${nm}`),
        onError: (e) => fireToast(`Save failed on ${nm}: <span class="am">${esc((e as Error)?.message ?? "error")}</span>`),
        onSettled: () => setSaving(null),
      },
    );
  };

  return (
    <section className="panel">
      <div className="panel-head">
        <h2>Many Grugs. <em>One cave.</em></h2>
        <p className="note">// Each persona is its own Check Run. Set it to BLOCK merge, WARN only, or OFF, per repo.</p>
      </div>
      <div className="card">
        <div className="card-head">
          <span>Personas</span>
          <span className="mono" style={{ textTransform: "none", letterSpacing: 0, marginLeft: "auto", display: "flex", gap: 8, alignItems: "center" }}>
            <label htmlFor="persona-repo">Repository</label>
            <select id="persona-repo" className="text" value={repo?.repo_id ?? ""} disabled={list.length === 0}
              onChange={(e) => setSelectedId(Number(e.target.value))}>
              {list.map((r) => <option key={r.repo_id} value={r.repo_id}>{r.full_name}</option>)}
            </select>
          </span>
        </div>
        <div className="card-body">
          {repos.isLoading && <div role="status" className="mono" style={{ fontSize: 12, color: "var(--muted)", padding: 8 }}>loading repos...</div>}
          {repos.isError && <div role="alert" className="mono" style={{ fontSize: 12, color: "var(--tomato)", padding: 8 }}>failed to load repos - modes unknown</div>}
          {!repos.isLoading && !repos.isError && !repo && <div role="status" className="mono" style={{ fontSize: 12, color: "var(--muted)", padding: 8 }}>No repo installed. Modes are set per repo.</div>}
          {repo && !repo.config.tpm_enabled && <div role="status" className="mono" style={{ fontSize: 12, color: "var(--muted)", padding: 8 }}>Grug is PAUSED on this repo; modes are saved but take effect once it is GUARDED.</div>}
          {PERSONAS.map((p) => {
            const flags = p.flags;
            const mode = repo && flags ? modeFromConfig(flags, repo.config) : undefined;
            const busy = saving === p.id;
            return (
              <div key={p.id} className={`pcard${p.modes.length > 0 && !flags ? " soon" : ""}`}>
                <div className="portrait"><img src={p.img} alt="" loading="lazy" decoding="async" /></div>
                <div className="body">
                  <div className="row1"><span className="tag">{p.code} · {p.name.toUpperCase()}</span></div>
                  <h3>{p.name}</h3>
                  <p className="desc">{p.desc}</p>
                  <div className="meta">{p.meta.map((m) => <span key={m}>{m}</span>)}</div>
                  {p.modes.length > 0 && !flags && (
                    <p className="mono" style={{ fontSize: 11, color: "var(--muted)", marginTop: 6 }}>{p.unwired ?? "Mode not configurable yet."}</p>
                  )}
                </div>
                <div className="ctrl">
                  {p.modes.length > 0 ? (
                    <div className="seg" aria-busy={busy}>
                      {p.modes.map((v) => (
                        <button key={v} data-v={v} className={mode === v ? "on" : ""}
                          disabled={!flags || !repo || busy}
                          title={flags ? undefined : "Not configurable yet - no backend setting for this persona's mode."}
                          onClick={() => flags && mode !== v && setMode(p, flags, v)}>{v.toUpperCase()}</button>
                      ))}
                    </div>
                  ) : (
                    <span className="state paused" title="No merge-gating check-run for this persona - it is informational by design.">{p.info ?? "advisory"}</span>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </section>
  );
}

function AppearancePanel({ local, setLocal, fireToast }: { local: ReturnType<typeof loadLocal>; setLocal: (p: Partial<ReturnType<typeof loadLocal>>) => void; fireToast: (h: string) => void }) {
  const tones: Record<string, string[]> = {
    caveman: ['<span class="to">×</span> guard · CVE-2026-1144 in lodash@4.17.20', '<span class="am">grug</span> "Lodash have hole. Hole let bad man in cave.', '       Grug not let bad man in cave. Grug block."'],
    professional: ['<span class="to">×</span> guard · CVE-2026-1144 in lodash@4.17.20', '<span class="am">grug</span> Vulnerable dependency detected (CVSS 8.8).', '       Merge blocked pending upgrade to 4.17.21+.'],
    deadpan: ['<span class="to">×</span> guard · CVE-2026-1144 in lodash@4.17.20', '<span class="am">grug</span> This is fine. This is not fine.', '       Blocked.'],
    custom: ['<span class="to">×</span> guard · CVE-2026-1144 in lodash@4.17.20', '<span class="am">grug</span> [ your custom template renders here ]', '       {{ finding }} · {{ severity }}'],
  };
  const preview = `<span class="mo"># ${esc(local.mood)}</span>\n` + (tones[local.tone] || tones.caveman).join("\n");
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>How Grug <em>look</em> and <em>talk</em>.</h2>
        <p className="note">// Pick the skin that shows on Check Runs and the tone Grug uses when he block your bad PR.</p>
      </div>
      <div className="card">
        <div className="card-head">Active skin</div>
        <div className="card-body">
          <SkinRadioGroup
            options={SKINS}
            value={local.skin}
            aria-label="Active skin"
            onChange={(s) => {
              setLocal({ skin: s.id });
              fireToast(`Skin → <span class="am">${s.cap}</span>`);
            }}
          />
        </div>
      </div>
      <div className="card">
        <div className="card-head">Failure tone</div>
        <div className="card-body">
          <div className="radios">
            {["caveman", "professional", "deadpan", "custom"].map((t) => (
              <button key={t} className={local.tone === t ? "on" : ""} onClick={() => setLocal({ tone: t })}>{t[0].toUpperCase() + t.slice(1)}</button>
            ))}
          </div>
          <FormField
            label="Mood sticker"
            description="The little badge stamped on every Check Run summary."
            style={{ marginTop: 8, borderBottom: "none", paddingBottom: 0 }}
          >
            {({ id, descriptionId }) => (
              <input
                id={id}
                className="text"
                value={local.mood}
                aria-describedby={descriptionId}
                onChange={(e) => setLocal({ mood: e.target.value })}
              />
            )}
          </FormField>
          <div className="ascii" style={{ marginTop: 14 }} dangerouslySetInnerHTML={{ __html: preview }} />
        </div>
      </div>
    </section>
  );
}

function UsagePanel() {
  // "no lies": there is no usage-metering or billing backend yet, so this panel
  // shows nothing invented — no fake "19/50 checks", no fake "$72/mo". An
  // honest placeholder stands in until the usage counter + billing land.
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>Usage &amp; <em>budget</em>.</h2>
        <p className="note">// Grug cost money to run. One day you cap the daily checks so Grug not eat your whole AWS bill.</p>
      </div>
      <div className="card">
        <div className="card-head">Daily PR-check budget</div>
        <div className="card-body">
          <div className="mono" style={{ fontSize: 12, color: "var(--muted)", padding: "6px 0", lineHeight: 1.7 }}>
            Grug not count checks yet.<br />
            // Usage metering and per-day caps arrive with the billing backend.<br />
            // No made-up numbers here — real counts show once Grug count for real.
          </div>
        </div>
      </div>
    </section>
  );
}

function NotificationsPanel({ notif, toggle }: { notif: Record<string, boolean>; toggle: (id: string) => void }) {
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>When Grug <em>shout</em>.</h2>
        <p className="note">// Grug never spam PR comments. Pick where the noise goes instead.</p>
      </div>
      <div className="card">
        <div className="card-head">Notification channels</div>
        <div className="card-body">
          {NOTIF.map((n) => (
            <FormField key={n.id} label={n.name} description={n.desc} labeling="labelledby">
              {({ labelId, descriptionId }) => (
                <ToggleSwitch
                  checked={!!notif[n.id]}
                  onChange={() => toggle(n.id)}
                  aria-labelledby={labelId}
                  aria-describedby={descriptionId}
                />
              )}
            </FormField>
          ))}
        </div>
      </div>
    </section>
  );
}

function AccountPanel({ me }: { me: { login: string; role: string } }) {
  const nav = useNavigate();
  const [revoking, setRevoking] = useState(false);
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>Account &amp; <em>org</em>.</h2>
        <p className="note">// Your GitHub connection and the dangerous buttons. Grug warned you.</p>
      </div>
      <div className="card">
        <div className="card-head">GitHub connection</div>
        <div className="card-body">
          <div className="field">
            <div className="lbl"><b>Signed in as</b><span>@{me.login} · {me.role}</span></div>
            <a className="btn sm ghost" href="https://github.com/apps/grug-tribe/installations/new">Manage on GitHub</a>
          </div>
          <FormField
            label="BYO model key"
            description={
              <>
                Grug use your own LLM key for Elder review. Never leaves your VPC.{" "}
                <span className="mono" style={{ color: "var(--muted)" }}>// storage not wired yet</span>
              </>
            }
          >
            {({ id, descriptionId }) => (
              <input
                id={id}
                className="text"
                type="password"
                placeholder="sk-… (not stored yet)"
                aria-describedby={descriptionId}
                disabled
              />
            )}
          </FormField>
        </div>
      </div>
      <div className="card danger-card">
        <div className="card-head">Danger zone</div>
        <div className="card-body">
          <FormField
            label="Pause all personas"
            description={
              <>
                Grug stops posting Check Runs everywhere until you flip it back.{" "}
                <span className="mono" style={{ color: "var(--muted)" }}>// not configurable yet - pause a repo from the Repositories panel</span>
              </>
            }
            labeling="labelledby"
          >
            {({ labelId, descriptionId }) => (
              <ToggleSwitch
                checked={false}
                disabled
                aria-labelledby={labelId}
                aria-describedby={descriptionId}
                title="Not configurable yet - there is no account-wide pause setting."
              />
            )}
          </FormField>
          <div className="field">
            <div className="lbl"><b>Sign out all sessions</b><span>Ends every active session for your account across all browsers and devices.</span></div>
            <button type="button" className="btn sm danger" disabled={revoking} onClick={async () => {
              setRevoking(true);
              try {
                await fetch(`${API_BASE}/api/v1/auth/revoke-sessions`, { method: "POST", credentials: "include" });
              } catch { /* ignore */ }
              nav("/", { replace: true });
            }}>{revoking ? "Revoking..." : "Revoke all sessions"}</button>
          </div>
          <div className="field">
            <div className="lbl"><b>Uninstall Grug</b><span>Removes the GitHub App and deletes all cave settings. Grug sad.</span></div>
            <a className="btn sm danger" href="https://github.com/apps/grug-tribe/installations/new">Uninstall</a>
          </div>
        </div>
      </div>
    </section>
  );
}

const _PERSONA_LABEL: Record<string, string> = {
  chief: "Chief",
  elder: "Elder",
  guard: "Guard",
  teller: "Teller",
  warder: "Warder",
  smasher: "Smasher",
  pulse: "Pulse",
  sentinel: "Sentinel",
};
const _VERDICT_SYM: Record<string, string> = { block: "×", warn: "!", pass: "✓", errored: "‼" };

function ActivityPanel({ installId }: { installId?: number }) {
  const [filter, setFilter] = useState("all");
  // Real Check-verdict feed (PRD #301 / S2). The `verdict` badge is derived
  // server-side; we render it verbatim. "No lies": real rows or an honest
  // empty state - never fabricated. ActivityPanel mounts only when the
  // Activity tab is active so landing on Repositories does not trigger an
  // unused full-partition activity scan on the API.
  const activity = useActivity(installId, filter);
  const rows = activity.data?.activity ?? [];
  // #305: re-run an errored row. Track which rows are mid-re-run so the ↻
  // becomes RE-RUNNING until the feed refreshes with the healed verdict.
  const rerun = useRerun(installId);
  const [rerunning, setRerunning] = useState<Set<string>>(new Set());
  const _rerunKey = (a: { repo: string; pr_number: number; persona: string }) =>
    `${a.repo}#${a.pr_number}#${a.persona}`;
  const doRerun = (a: { repo: string; pr_number: number; persona: string }) => {
    setRerunning((s) => new Set(s).add(_rerunKey(a)));
    rerun.mutate({ repo: a.repo, pr_number: a.pr_number, persona: a.persona });
  };
  // #306: re-run ALL errored rows in one click (outage recovery).
  const rerunAll = useRerunAll(installId);
  const erroredRows = rows.filter((a) => a.verdict === "errored");
  const doRerunAll = () => {
    setRerunning((s) => {
      const n = new Set(s);
      erroredRows.forEach((a) => n.add(_rerunKey(a)));
      return n;
    });
    rerunAll.mutate();
  };
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>What Grug <em>did</em>.</h2>
        <p className="note">// Live feed of Check Runs across guarded repos. Newest first. Grug never forget.</p>
      </div>
      <div className="card">
        <div className="card-head"><span>Recent check runs</span><span className="mono" style={{ textTransform: "none", letterSpacing: 0, color: "var(--muted)", marginLeft: "auto" }}>all guarded repos</span></div>
        <div className="card-body">
          <div className="toolbar">
            <div className="seg">
              {["all", "block", "warn", "pass", "errored"].map((f) => (
                <button key={f} className={filter === f ? "on" : ""} onClick={() => setFilter(f)}>{f.toUpperCase()}</button>
              ))}
            </div>
            {erroredRows.length > 0 && (
              <button className="rerun-all-btn" style={{ marginLeft: "auto" }} disabled={rerunAll.isPending}
                onClick={doRerunAll} title="Re-run every errored check">
                ↻ Re-run all errored ({erroredRows.length})
              </button>
            )}
          </div>
          {activity.isLoading && <div role="status" className="mono" style={{ fontSize: 12, color: "var(--muted)", padding: 8 }}>loading…</div>}
          {activity.isError && <div role="alert" className="mono" style={{ fontSize: 12, color: "var(--tomato)", padding: 8 }}>failed to load activity</div>}
          {!activity.isLoading && rows.map((a) => (
            <div className="afeed-row" key={`${a.head_sha}-${a.persona}`}>
              <div className={`vico ${a.verdict}`}>{_VERDICT_SYM[a.verdict] ?? "•"}</div>
              <div className="who2"><b>{_PERSONA_LABEL[a.persona] ?? a.persona}</b> <span className="repo2">{a.repo} · #{a.pr_number}</span><span className="msg">{a.summary}</span></div>
              <span className={`verdict ${a.verdict}`}>{a.verdict.toUpperCase()}</span>
              <span className="ago mono">{a.head_sha.slice(0, 7)}</span>
              {a.verdict === "errored" && (
                rerunning.has(_rerunKey(a))
                  ? <span role="status" className="rerunning mono" title="Re-run queued">RE-RUNNING…</span>
                  : <button className="rerun-btn" title="Re-run this check" aria-label="Re-run" onClick={() => doRerun(a)}>↻</button>
              )}
            </div>
          ))}
          {!activity.isLoading && !activity.isError && rows.length === 0 && (
            <div role="status" className="mono" style={{ fontSize: 12, color: "var(--muted)", padding: 8, lineHeight: 1.7 }}>
              Grug calm. No runs yet.<br />
              // The Check-Run feed lights up here once Grug start posting verdicts on your PRs.
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
