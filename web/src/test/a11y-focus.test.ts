import { describe, expect, it } from "vitest";

// Contract tests for the shared WCAG 2.2 Level AA focus ring, sticky-header
// scroll offset, and physical target size foundation (web/public/a11y-focus.css,
// HTML entry points, and web/src/routes/dashboard-grug.css).
//
// Oracles are anchored directly to WCAG 2.2 W3C criteria:
// - SC 2.4.7 Focus Visible / Techniques C40, C45, G195 / Failure F78:
//   keyboard-focusable controls show a two-color focus indicator (outline +
//   contrasting halo) and .search:focus-within restores focus visibility when
//   .search input removes its native outline.
// - SC 2.4.11 Focus Not Obscured (Minimum) / Technique C43 / Failure F110:
//   html scroll-padding-top clears sticky header.nav (96px) and stacked
//   header.nav + .col-header on desktop legal pages (136px), resetting to 96px
//   below 820px where .col-header becomes position: static.
// - SC 2.5.8 Target Size (Minimum) / Technique C42:
//   interactive targets measure at least 24x24 CSS pixels.

const fsModule = "node:fs";
const pathModule = "node:path";
const urlModule = "node:url";

const WCAG_MIN_TARGET_PX = 24;
const STICKY_NAV_OFFSET_PX = 96;
const LEGAL_STACKED_OFFSET_PX = 136;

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

describe("shared WCAG focus ring and scroll-padding stylesheet (web/public/a11y-focus.css)", () => {
  it("is linked by all static HTML pages and the SPA entry point", async () => {
    const entryPoints = [
      ["public", "index.html"],
      ["public", "Privacy.html"],
      ["public", "Terms.html"],
      ["app.html"],
    ];

    for (const segments of entryPoints) {
      const html = await readWebFile(...segments);
      const doc = new DOMParser().parseFromString(html, "text/html");
      const link = doc.querySelector('head link[rel="stylesheet"][href="/a11y-focus.css"]');
      expect(link, `${segments.join("/")} must link /a11y-focus.css`).not.toBeNull();
    }
  });

  it("defines a two-color :focus-visible ring, forced-colors fallback, and html scroll-padding-top", async () => {
    const css = await readWebFile("public", "a11y-focus.css");

    // WCAG 2.4.11 / Technique C43: clear sticky header.nav (74px-79px).
    const htmlBlock = extractRuleBlock(css, /(?:^|\n)html\s*\{([^}]*)\}/s);
    expect(parsePxProp(htmlBlock, "scroll-padding-top")).toBeGreaterThanOrEqual(
      STICKY_NAV_OFFSET_PX,
    );

    // WCAG 2.4.7 / Techniques C40, C45, G195: visible outline + offset + contrasting halo.
    const focusBlock = extractRuleBlock(css, /:focus-visible[^{]*\{([^}]*)\}/s);
    expect(focusBlock).toMatch(/outline\s*:\s*3px\s+solid\s+var\(--ink/i);
    expect(parsePxProp(focusBlock, "outline-offset")).toBeGreaterThanOrEqual(2);
    expect(focusBlock).toMatch(/box-shadow\s*:/i);

    // Windows High Contrast Mode (forced-colors: active) keeps an explicit outline.
    expect(css).toMatch(/@media\s*\(\s*forced-colors\s*:\s*active\s*\)\s*\{[\s\S]*outline\s*:/i);
  });

  it("sets desktop 136px and narrow-viewport 96px scroll-padding-top overrides on Privacy and Terms pages", async () => {
    for (const legal of ["Privacy.html", "Terms.html"]) {
      const html = await readWebFile("public", legal);

      const desktopHtmlBlock = extractRuleBlock(html, /\n\s*html\s*\{\s*([^}]*scroll-padding-top[^}]*)\}/);
      expect(
        parsePxProp(desktopHtmlBlock, "scroll-padding-top"),
        `${legal} desktop html scroll-padding-top must clear sticky header.nav + .col-header`,
      ).toBe(LEGAL_STACKED_OFFSET_PX);

      const narrowMediaBlock = extractRuleBlock(
        html,
        /@media\s*\(\s*max-width\s*:\s*820px\s*\)\s*\{([\s\S]*?)\n\s*\}/,
      );
      expect(narrowMediaBlock, `${legal} must keep .col-header static under 820px`).toMatch(
        /\.col-header\s*\{\s*position\s*:\s*static\s*;\s*\}/,
      );
      const narrowHtmlBlock = extractRuleBlock(narrowMediaBlock, /html\s*\{([^}]*)\}/);
      expect(
        parsePxProp(narrowHtmlBlock, "scroll-padding-top"),
        `${legal} narrow viewport must reset html scroll-padding-top to single-header clearance`,
      ).toBe(STICKY_NAV_OFFSET_PX);
    }
  });
});

describe("dashboard focus-within and WCAG 2.5.8 target sizes (web/src/routes/dashboard-grug.css)", () => {
  it("fixes WCAG Failure F78 with a visible focus ring on .grug-dash .search:focus-within", async () => {
    const css = await readWebFile("src", "routes", "dashboard-grug.css");

    const searchFocusBlock = extractRuleBlock(css, /\.grug-dash\s+\.search:focus-within\s*\{([^}]*)\}/);
    expect(searchFocusBlock).toMatch(/outline\s*:\s*3px\s+solid\s+var\(--ink\)/i);
    expect(parsePxProp(searchFocusBlock, "outline-offset")).toBeGreaterThanOrEqual(2);
    expect(searchFocusBlock).toMatch(/box-shadow\s*:/i);

    const searchInputBlock = extractRuleBlock(css, /\.grug-dash\s+\.search\s+input\s*\{([^}]*)\}/);
    expect(searchInputBlock).toMatch(/border\s*:\s*none/i);
    expect(parsePxProp(searchInputBlock, "min-height")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);
  });

  it("keeps :focus-visible distinct from .skin.act selection outline", async () => {
    const css = await readWebFile("src", "routes", "dashboard-grug.css");

    const activeSkinBlock = extractRuleBlock(css, /\.grug-dash\s+\.skin\.act\s*\{([^}]*)\}/);
    const focusSkinBlock = extractRuleBlock(css, /\.grug-dash\s+\.skin:focus-visible\s*\{([^}]*)\}/);

    expect(activeSkinBlock).toMatch(/outline\s*:\s*3px\s+solid\s+var\(--amber\)/i);
    expect(focusSkinBlock).toMatch(/outline\s*:\s*3px\s+solid\s+var\(--ink\)/i);
  });

  it("enforces >= 24x24px physical dimensions on compact dashboard and admin controls", async () => {
    const css = await readWebFile("src", "routes", "dashboard-grug.css");

    const tapeX = extractRuleBlock(css, /\.grug-dash\s+\.tape-x\s*\{([^}]*)\}/);
    expect(parsePxProp(tapeX, "min-width")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);
    expect(parsePxProp(tapeX, "min-height")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);

    const sw = extractRuleBlock(css, /\.grug-dash\s+\.sw\s*\{([^}]*)\}/);
    expect(parsePxProp(sw, "width")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);
    expect(parsePxProp(sw, "height")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);

    const swThumb = extractRuleBlock(css, /\.grug-dash\s+\.sw::after\s*\{([^}]*)\}/);
    const swOnThumb = extractRuleBlock(css, /\.grug-dash\s+\.sw\.on::after\s*\{([^}]*)\}/);
    expect(parsePxProp(swThumb, "width")).toBe(18);
    expect(parsePxProp(swThumb, "height")).toBe(18);
    expect(parsePxProp(swOnThumb, "left")).toBe(20);

    const fixBtn = extractRuleBlock(css, /\.grug-dash\s+\.repo\s+\.fixbtn\s*\{([^}]*)\}/);
    expect(parsePxProp(fixBtn, "min-width")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);
    expect(parsePxProp(fixBtn, "min-height")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);

    const rerunBtn = extractRuleBlock(css, /\.afeed-row\s+\.rerun-btn\s*\{([^}]*)\}/s);
    expect(parsePxProp(rerunBtn, "min-width")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);
    expect(parsePxProp(rerunBtn, "min-height")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);

    const selectText = extractRuleBlock(css, /\.grug-dash\s+select\.text\s*\{([^}]*)\}/);
    expect(parsePxProp(selectText, "min-height")).toBeGreaterThanOrEqual(WCAG_MIN_TARGET_PX);
  });
});
