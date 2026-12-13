import { describe, expect, it } from "vitest";

// Contract tests for the shared WCAG 2.2 Level AA stylesheet (web/public/grug-tokens.css)
// and its consumers across static HTML pages and the React SPA.
//
// Oracles are anchored directly to WCAG 2.2 W3C criteria:
// - SC 1.4.3 Contrast (Minimum) / Technique G18: >= 4.5:1 for normal text using
//   the W3C relative luminance formula L = 0.2126*R + 0.7152*G + 0.0722*B and
//   contrast ratio (L1 + 0.05) / (L2 + 0.05).
// - SC 1.4.1 Use of Color / Technique G182 / Failure F73: inline footer links
//   (.foot-bottom a, .foot-inner a) must have persistent text-decoration: underline.

const fsModule = "node:fs";
const pathModule = "node:path";
const urlModule = "node:url";

const WCAG_AA_NORMAL_TEXT = 4.5;

async function readWebFile(...segments: string[]): Promise<string> {
  const { readFileSync } = await import(/* @vite-ignore */ fsModule);
  const { dirname, resolve } = await import(/* @vite-ignore */ pathModule);
  const { fileURLToPath } = await import(/* @vite-ignore */ urlModule);
  const here = dirname(fileURLToPath(import.meta.url));
  const filePath = resolve(here, "..", "..", ...segments);
  return readFileSync(filePath, "utf8");
}

function relativeLuminance(hex: string): number {
  const clean = hex.replace(/^#/, "");
  const full = clean.length === 3
    ? clean.split("").map((c) => c + c).join("")
    : clean;
  const rgb = [0, 2, 4].map((offset) => {
    const channel = parseInt(full.slice(offset, offset + 2), 16) / 255;
    return channel <= 0.04045
      ? channel / 12.92
      : Math.pow((channel + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
}

function contrastRatio(hexA: string, hexB: string): number {
  const lumA = relativeLuminance(hexA);
  const lumB = relativeLuminance(hexB);
  const lighter = Math.max(lumA, lumB);
  const darker = Math.min(lumA, lumB);
  return (lighter + 0.05) / (darker + 0.05);
}

function extractCustomProperties(css: string): Record<string, string> {
  const tokens: Record<string, string> = {};
  const matches = css.matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/gi);
  for (const match of matches) {
    tokens[match[1]] = match[2].trim();
  }
  return tokens;
}

describe("shared WCAG token stylesheet (web/public/grug-tokens.css)", () => {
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
      const link = doc.querySelector('head link[rel="stylesheet"][href="/grug-tokens.css"]');
      expect(link, `${segments.join("/")} must link /grug-tokens.css`).not.toBeNull();
    }
  });

  it("satisfies WCAG 2.2 SC 1.4.3 (>= 4.5:1) for all normal-text token pairs", async () => {
    const css = await readWebFile("public", "grug-tokens.css");
    expect(css).toMatch(/:root\s*,\s*\.grug-dash\s*\{/);

    const tokens = extractCustomProperties(css);
    const pairs: Array<[string, string, string]> = [
      ["--muted on --bg-2", tokens["--muted"], tokens["--bg-2"]],
      ["--muted on --bg", tokens["--muted"], tokens["--bg"]],
      ["--muted on --paper", tokens["--muted"], tokens["--paper"]],
      ["#ffffff on --muted (errored badge)", "#ffffff", tokens["--muted"]],
      ["#ffffff on --tomato (danger/block)", "#ffffff", tokens["--tomato"]],
      ["--tomato on #fde6df (danger card header)", tokens["--tomato"], "#fde6df"],
      ["--tomato on --paper", tokens["--tomato"], tokens["--paper"]],
      ["--tomato on --bg", tokens["--tomato"], tokens["--bg"]],
      ["--amber-deep on --bg-2", tokens["--amber-deep"], tokens["--bg-2"]],
      ["--amber-deep on --bg", tokens["--amber-deep"], tokens["--bg"]],
      ["--amber-deep on --paper", tokens["--amber-deep"], tokens["--paper"]],
      ["--amber-deep-warm on --bg-2", tokens["--amber-deep-warm"], tokens["--bg-2"]],
      ["--amber-deep-warm on --bg", tokens["--amber-deep-warm"], tokens["--bg"]],
      ["--amber-deep-warm on --paper", tokens["--amber-deep-warm"], tokens["--paper"]],
      ["#ffffff on --preview-bg (.cap.preview)", "#ffffff", tokens["--preview-bg"]],
      ["--ink on --amber (StatStrip amber cell)", tokens["--ink"], tokens["--amber"]],
      ["--amber on --ink (footer links)", tokens["--amber"], tokens["--ink"]],
    ];

    for (const [label, fg, bg] of pairs) {
      expect(fg, `missing foreground token for ${label}`).toMatch(/^#[0-9a-f]{6}$/i);
      expect(bg, `missing background token for ${label}`).toMatch(/^#[0-9a-f]{6}$/i);
      expect(contrastRatio(fg, bg), `${label} (${fg} on ${bg})`).toBeGreaterThanOrEqual(
        WCAG_AA_NORMAL_TEXT,
      );
    }
  });

  it("enforces persistent underlines on inline footer links without text-decoration: none overrides", async () => {
    const sharedCss = await readWebFile("public", "grug-tokens.css");
    expect(sharedCss).toMatch(
      /\.foot-bottom\s+a\s*,\s*\.foot-inner\s+a\s*\{[^}]*text-decoration:\s*underline;[^}]*text-underline-offset:\s*2px;/s,
    );

    const consumers = [
      ["public", "index.html"],
      ["public", "Privacy.html"],
      ["public", "Terms.html"],
      ["src", "routes", "dashboard-grug.css"],
    ];

    for (const segments of consumers) {
      const content = await readWebFile(...segments);
      expect(content, `${segments.join("/")} must not strip .foot-bottom a underlines`).not.toMatch(
        /\.foot-bottom\s+a\s*\{[^}]*text-decoration:\s*none/i,
      );
      expect(content, `${segments.join("/")} must not strip .foot-inner a underlines`).not.toMatch(
        /\.foot-inner\s+a\s*\{[^}]*text-decoration:\s*none/i,
      );
    }
  });

  it("removes duplicated token blocks and fixes StatStrip amber label contrast in dashboard-grug.css", async () => {
    const dashCss = await readWebFile("src", "routes", "dashboard-grug.css");
    const grugDashBlock = dashCss.match(/\.grug-dash\s*\{([^}]*)\}/s)?.[1] ?? "";
    expect(grugDashBlock).not.toMatch(/--muted\s*:/);
    expect(grugDashBlock).not.toMatch(/--tomato\s*:/);
    expect(grugDashBlock).not.toMatch(/--amber-deep\s*:/);

    expect(dashCss).toMatch(
      /\.grug-dash\s+\.statstrip\s+\.cell\.amber\s+\.k\s*\{\s*color:\s*var\(--ink\);\s*\}/,
    );
  });

  it("updates landing preview badge, warm legal overrides, and accent presets to WCAG AA values", async () => {
    const indexHtml = await readWebFile("public", "index.html");
    expect(indexHtml).toMatch(/\.cap\.preview\s*\{\s*background:\s*var\(--preview-bg\);/);
    expect(indexHtml).not.toMatch(/#7a7064|#e0502a|#d97706|#b5820a/i);

    const amberPreset = indexHtml.match(/amber:\s*\{\s*'--amber':'([^']+)',\s*'--amber-deep':'([^']+)'\s*\}/);
    const tomatoPreset = indexHtml.match(/tomato:\s*\{\s*'--amber':'([^']+)',\s*'--amber-deep':'([^']+)'\s*\}/);
    expect(amberPreset).not.toBeNull();
    expect(tomatoPreset).not.toBeNull();
    expect(contrastRatio(amberPreset![2], "#f3ecdb")).toBeGreaterThanOrEqual(WCAG_AA_NORMAL_TEXT);
    expect(contrastRatio("#ffffff", tomatoPreset![1])).toBeGreaterThanOrEqual(WCAG_AA_NORMAL_TEXT);

    for (const legal of ["Privacy.html", "Terms.html"]) {
      const html = await readWebFile("public", legal);
      expect(html).toMatch(/--amber-deep:\s*var\(--amber-deep-warm\);/);
      expect(html).not.toMatch(/#7a7064|#e0502a|#d97706/i);
    }
  });

  it("aligns Tailwind @theme cave tokens without altering dark-mode base rules in web/src/index.css", async () => {
    const indexCss = await readWebFile("src", "index.css");
    const tokens = extractCustomProperties(indexCss);

    expect(contrastRatio(tokens["--color-cave-muted"], tokens["--color-cave-bg2"])).toBeGreaterThanOrEqual(
      WCAG_AA_NORMAL_TEXT,
    );
    expect(contrastRatio(tokens["--color-cave-amber-deep"], tokens["--color-cave-bg2"])).toBeGreaterThanOrEqual(
      WCAG_AA_NORMAL_TEXT,
    );
    expect(contrastRatio("#ffffff", tokens["--color-cave-tomato"])).toBeGreaterThanOrEqual(
      WCAG_AA_NORMAL_TEXT,
    );
    expect(contrastRatio(tokens["--color-cave-tomato"], "#fde6df")).toBeGreaterThanOrEqual(
      WCAG_AA_NORMAL_TEXT,
    );

    // Guardrail: dark-mode base rules outside .grug-dash remain unchanged.
    expect(indexCss).toMatch(/color-scheme:\s*dark;/);
    expect(indexCss).toMatch(/background:\s*#0a0a0a;/);
  });
});
