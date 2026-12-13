import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TAPE_PAUSED_STORAGE_KEY } from "../components/TickerTape";

// Contract tests for WCAG 2.2 motion accessibility across static HTML pages
// (web/public/index.html, Privacy.html, Terms.html), the static helper
// (web/public/assets/ticker-controls.js), and SPA stylesheets
// (web/src/routes/dashboard-grug.css, web/src/index.css).
//
// Oracles are anchored directly to WCAG 2.2 W3C criteria:
// - SC 2.2.2 Pause, Stop, Hide / Techniques G4, G186:
//   every scrolling .tape bar provides a keyboard-accessible Pause/Play button
//   persisting grug_tape_paused in localStorage and stopping .tape-track motion
//   with padding-left: 0 so text stays visible inside the bar.
// - SC 2.2.2 / Technique G11:
//   blinking .eyebrow .blob indicators stop within 5 seconds (1.6s * 3 = 4.8s).
// - SC 2.3.3 Animation from Interactions / Technique C39:
//   @media (prefers-reduced-motion: reduce) disables .tape-track and .blob
//   animations across all static and SPA stylesheets.
// - SC 2.5.8 Target Size (Minimum):
//   .tape-toggle and .tape-x enforce >= 24x24 CSS pixel targets.

const fsModule = "node:fs";
const pathModule = "node:path";
const urlModule = "node:url";

const WCAG_MIN_TARGET_PX = 24;
const WCAG_G11_MAX_BLINK_SECONDS = 5;

async function readWebFile(...segments: string[]): Promise<string> {
  const { readFileSync } = await import(/* @vite-ignore */ fsModule);
  const { dirname, resolve } = await import(/* @vite-ignore */ pathModule);
  const { fileURLToPath } = await import(/* @vite-ignore */ urlModule);
  const here = dirname(fileURLToPath(import.meta.url));
  const filePath = resolve(here, "..", "..", ...segments);
  return readFileSync(filePath, "utf8");
}

function extractRuleBlock(css: string, selectorPattern: RegExp): string {
  const match = css.match(selectorPattern);
  return match?.[1] ?? "";
}

function parsePxProp(block: string, prop: string): number {
  const match = block.match(new RegExp(`(?:^|[;\\s])${prop}\\s*:\\s*(\\d+(?:\\.\\d+)?)px`, "i"));
  return match ? Number(match[1]) : NaN;
}

function assertBoundedBlinkAnimation(declaration: string, label: string): void {
  expect(declaration, `${label} must not blink infinitely (WCAG G11)`).not.toMatch(/\binfinite\b/i);
  const match = declaration.match(/(\d+(?:\.\d+)?)s\s+[\w-]+\s+(\d+)\b/i);
  expect(match, `${label} must declare an explicit duration and iteration count`).not.toBeNull();
  const durationSec = Number(match![1]);
  const iterations = Number(match![2]);
  expect(durationSec * iterations, `${label} blink duration must be <= 5s (WCAG G11)`).toBeLessThanOrEqual(
    WCAG_G11_MAX_BLINK_SECONDS,
  );
}

describe("static HTML ticker controls and reduced-motion CSS (WCAG 2.2 SC 2.2.2 / C39 / 2.5.8)", () => {
  const staticPages = ["index.html", "Privacy.html", "Terms.html"] as const;

  it("loads /assets/ticker-controls.js and defines paused, target-size, and reduced-motion rules on all static pages", async () => {
    for (const page of staticPages) {
      const html = await readWebFile("public", page);
      const doc = new DOMParser().parseFromString(html, "text/html");

      const script = doc.querySelector('script[src="/assets/ticker-controls.js"]');
      expect(script, `${page} must load /assets/ticker-controls.js`).not.toBeNull();

      const tapeBlock = extractRuleBlock(html, /\.tape\s*\{([^}]*)\}/s);
      expect(tapeBlock, `${page} .tape must be position: relative`).toMatch(/position\s*:\s*relative/i);

      const pausedTrack = extractRuleBlock(html, /\.tape\.paused\s+\.tape-track\s*\{([^}]*)\}/s);
      expect(pausedTrack, `${page} paused .tape-track must stop animation`).toMatch(/animation\s*:\s*none/i);
      expect(pausedTrack, `${page} paused .tape-track must remove padding-left: 100%`).toMatch(
        /padding-left\s*:\s*0/i,
      );

      const toggleBtn = extractRuleBlock(html, /\.tape-toggle\s*\{([^}]*)\}/s);
      expect(parsePxProp(toggleBtn, "min-width"), `${page} .tape-toggle min-width`).toBeGreaterThanOrEqual(
        WCAG_MIN_TARGET_PX,
      );
      expect(parsePxProp(toggleBtn, "min-height"), `${page} .tape-toggle min-height`).toBeGreaterThanOrEqual(
        WCAG_MIN_TARGET_PX,
      );

      const reducedMotion = extractRuleBlock(
        html,
        /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{([\s\S]*?)\n\s*\}/,
      );
      expect(reducedMotion, `${page} must stop .tape-track under prefers-reduced-motion`).toMatch(
        /\.tape-track\s*\{[^}]*animation\s*:\s*none[^}]*padding-left\s*:\s*0/i,
      );
      expect(reducedMotion, `${page} must stop .eyebrow .blob under prefers-reduced-motion`).toMatch(
        /\.eyebrow\s+\.blob\s*\{[^}]*animation\s*:\s*none/i,
      );
    }
  });
});

describe("bounded blink indicators and reduced-motion rules across static and SPA stylesheets (WCAG G11 / C39)", () => {
  it("caps .eyebrow .blob blink animations to <= 5 seconds in index.html, dashboard-grug.css, and index.css", async () => {
    const landingHtml = await readWebFile("public", "index.html");
    const landingBlob = extractRuleBlock(landingHtml, /\.eyebrow\s+\.blob\s*\{([^}]*)\}/s);
    assertBoundedBlinkAnimation(landingBlob, "web/public/index.html .eyebrow .blob");

    const dashCss = await readWebFile("src", "routes", "dashboard-grug.css");
    const pageheadBlob = extractRuleBlock(dashCss, /\.grug-dash\s+\.pagehead\s+\.eyebrow\s+\.blob\s*\{([^}]*)\}/s);
    const signinBlob = extractRuleBlock(dashCss, /\.grug-dash\s+\.signin-stage\s+\.eyebrow\s+\.blob\s*\{([^}]*)\}/s);
    assertBoundedBlinkAnimation(pageheadBlob, "dashboard-grug.css .pagehead .eyebrow .blob");
    assertBoundedBlinkAnimation(signinBlob, "dashboard-grug.css .signin-stage .eyebrow .blob");

    const indexCss = await readWebFile("src", "index.css");
    const blinkTokenMatch = indexCss.match(/--animate-blink\s*:\s*([^;]+);/);
    expect(blinkTokenMatch).not.toBeNull();
    assertBoundedBlinkAnimation(blinkTokenMatch![1], "web/src/index.css --animate-blink");
  });

  it("defines paused .tape-track, >= 24x24px .tape-toggle, and prefers-reduced-motion in dashboard-grug.css and index.css", async () => {
    const dashCss = await readWebFile("src", "routes", "dashboard-grug.css");

    const pausedTrack = extractRuleBlock(dashCss, /\.grug-dash\s+\.tape\.paused\s+\.tape-track\s*\{([^}]*)\}/s);
    expect(pausedTrack).toMatch(/animation\s*:\s*none/i);
    expect(pausedTrack).toMatch(/padding-left\s*:\s*0/i);

    const toggleBtn = extractRuleBlock(dashCss, /\.grug-dash\s+\.tape-toggle\s*\{([^}]*)\}/s);
    expect(parsePxProp(toggleBtn, "min-width")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);
    expect(parsePxProp(toggleBtn, "min-height")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);

    const dashReduced = extractRuleBlock(
      dashCss,
      /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{([\s\S]*?)\n\}/,
    );
    expect(dashReduced).toMatch(/\.grug-dash\s+\.tape-track\s*\{[^}]*animation\s*:\s*none[^}]*padding-left\s*:\s*0/i);
    expect(dashReduced).toMatch(/\.eyebrow\s+\.blob\s*\{[^}]*animation\s*:\s*none/i);

    const indexCss = await readWebFile("src", "index.css");
    const indexReduced = extractRuleBlock(
      indexCss,
      /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{([\s\S]*?)\n\}/,
    );
    expect(indexReduced).toMatch(/--animate-tape-scroll\s*:\s*none/i);
    expect(indexReduced).toMatch(/--animate-blink\s*:\s*none/i);
    expect(indexReduced).toMatch(/\.tape-track[\s\S]*animation\s*:\s*none/i);
    expect(indexReduced).toMatch(/padding-left\s*:\s*0/i);
  });
});

describe("static ticker-controls.js runtime behavior (WCAG 2.2 SC 2.2.2)", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
    localStorage.clear();
  });

  afterEach(() => {
    document.body.innerHTML = "";
    vi.restoreAllMocks();
  });

  it("injects Pause/Play control into .tape, toggles .paused class, and persists grug_tape_paused", async () => {
    const script = await readWebFile("public", "assets", "ticker-controls.js");
    document.body.innerHTML = '<div class="tape"><div class="tape-track"><span>GRUG CRUSH BUG.</span></div></div>';

    // Execute the dependency-free static helper in the jsdom window context.
    new Function(script)();

    const tape = document.querySelector(".tape")!;
    const btn = tape.querySelector("button.tape-toggle") as HTMLButtonElement | null;
    expect(btn).not.toBeNull();
    expect(btn?.getAttribute("type")).toBe("button");
    expect(btn?.getAttribute("aria-pressed")).toBe("false");
    expect(btn?.getAttribute("aria-label")).toBe("Pause scrolling ticker");
    expect(tape.classList.contains("paused")).toBe(false);

    btn!.click();
    expect(tape.classList.contains("paused")).toBe(true);
    expect(btn?.getAttribute("aria-pressed")).toBe("true");
    expect(btn?.getAttribute("aria-label")).toBe("Play scrolling ticker");
    expect(localStorage.getItem(TAPE_PAUSED_STORAGE_KEY)).toBe("1");

    // Re-running on a freshly loaded static page honors persisted pause state immediately.
    document.body.innerHTML = '<div class="tape"><div class="tape-track"><span>GRUG NOT SELL YOU.</span></div></div>';
    new Function(script)();

    const reloadedTape = document.querySelector(".tape")!;
    const reloadedBtn = reloadedTape.querySelector("button.tape-toggle") as HTMLButtonElement;
    expect(reloadedTape.classList.contains("paused")).toBe(true);
    expect(reloadedBtn.getAttribute("aria-pressed")).toBe("true");
    expect(reloadedBtn.getAttribute("aria-label")).toBe("Play scrolling ticker");
  });

  it("handles localStorage failures without throwing", async () => {
    const script = await readWebFile("public", "assets", "ticker-controls.js");
    document.body.innerHTML = '<div class="tape"><div class="tape-track"><span>GRUG CRUSH BUG.</span></div></div>';

    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("SecurityError", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("QuotaExceededError", "QuotaExceededError");
    });

    expect(() => new Function(script)()).not.toThrow();
    const btn = document.querySelector("button.tape-toggle") as HTMLButtonElement;
    expect(() => btn.click()).not.toThrow();
    expect(document.querySelector(".tape")?.classList.contains("paused")).toBe(true);
  });
});
