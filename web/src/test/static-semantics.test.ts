import { describe, expect, it } from "vitest";

// Contract tests for static HTML page semantics and skip-link CSS across
// web/public/index.html, web/public/Privacy.html, web/public/Terms.html, and
// web/src/routes/dashboard-grug.css.
//
// Oracles are anchored directly to WCAG 2.2 W3C criteria:
// - SC 2.4.1 Bypass Blocks: every static page exposes <a class="skip-link"
//   href="#main-content"> before .tape, targeting <main id="main-content"
//   tabindex="-1">, with off-screen-until-focus CSS in both static pages and
//   dashboard-grug.css.
// - SC 1.3.1 Info and Relationships / ARIA11 / ARIA13 / axe region &
//   aria-hidden-focus: .tape is a labeled region (role="region"
//   aria-label="Announcements") without aria-hidden="true" so the focusable
//   .tape-toggle button injected by /assets/ticker-controls.js remains
//   keyboard-accessible inside a landmark.
// - SC 1.3.1 / Technique G141 (heading-order): headings start at h1 and never
//   skip a rank (nextLevel - prevLevel <= 1).
// - SC 2.1.1 Keyboard / Technique G202 (scrollable-region-focusable):
//   horizontally scrollable <pre class="ascii"> blocks on Privacy.html and
//   Terms.html expose tabindex="0", role="region", and a descriptive aria-label.

const fsModule = "node:fs";
const pathModule = "node:path";
const urlModule = "node:url";

const STATIC_PAGES = ["index.html", "Privacy.html", "Terms.html"] as const;

async function readWebFile(...segments: string[]): Promise<string> {
  const { readFileSync } = await import(/* @vite-ignore */ fsModule);
  const { dirname, resolve } = await import(/* @vite-ignore */ pathModule);
  const { fileURLToPath } = await import(/* @vite-ignore */ urlModule);
  const here = dirname(fileURLToPath(import.meta.url));
  const filePath = resolve(here, "..", "..", ...segments);
  return readFileSync(filePath, "utf8");
}

function parseDoc(html: string): Document {
  return new DOMParser().parseFromString(html, "text/html");
}

describe("static HTML landmarks, skip links, heading order, and keyboard scrolling (WCAG 2.2 SC 2.4.1 / 1.3.1 / 2.1.1)", () => {
  it("renders a skip link before .tape targeting <main id='main-content' tabindex='-1'> on all static pages", async () => {
    for (const page of STATIC_PAGES) {
      const html = await readWebFile("public", page);
      const doc = parseDoc(html);

      const skipLink = doc.querySelector('a.skip-link[href="#main-content"]');
      const tape = doc.querySelector(".tape");
      const main = doc.querySelector("main#main-content");

      expect(skipLink, `${page} must include a.skip-link targeting #main-content`).not.toBeNull();
      expect(skipLink?.textContent?.trim()).toBe("Skip to main content");
      expect(tape, `${page} must include .tape`).not.toBeNull();
      expect(
        Boolean(skipLink!.compareDocumentPosition(tape!) & Node.DOCUMENT_POSITION_FOLLOWING),
        `${page} skip link must precede .tape in DOM order`,
      ).toBe(true);

      expect(main, `${page} must include <main id="main-content">`).not.toBeNull();
      expect(main?.getAttribute("tabindex")).toBe("-1");
      expect(doc.querySelectorAll("main")).toHaveLength(1);
    }
  });

  it("labels .tape as an Announcements region without aria-hidden so .tape-toggle stays focusable", async () => {
    for (const page of STATIC_PAGES) {
      const html = await readWebFile("public", page);
      const doc = parseDoc(html);

      const tape = doc.querySelector(".tape");
      expect(tape, `${page} must have .tape`).not.toBeNull();
      expect(tape?.getAttribute("role"), `${page} .tape must have role="region"`).toBe("region");
      expect(tape?.getAttribute("aria-label"), `${page} .tape must label Announcements`).toBe("Announcements");
      expect(tape?.getAttribute("aria-hidden"), `${page} .tape must not set aria-hidden`).toBeNull();

      const primaryNav = doc.querySelector("header.nav nav.links");
      expect(primaryNav?.getAttribute("aria-label"), `${page} primary nav must be labeled`).toBe("Primary");
    }
  });

  it("maintains sequential heading levels with zero skipped ranks across all static pages (WCAG G141)", async () => {
    for (const page of STATIC_PAGES) {
      const html = await readWebFile("public", page);
      const doc = parseDoc(html);

      const headings = Array.from(doc.querySelectorAll("h1, h2, h3, h4, h5, h6"));
      expect(headings.length, `${page} must contain headings`).toBeGreaterThan(0);

      const levels = headings.map((h) => Number(h.tagName.slice(1)));
      expect(levels[0], `${page} first heading must be h1`).toBe(1);

      for (let i = 1; i < levels.length; i += 1) {
        expect(
          levels[i] - levels[i - 1],
          `${page} heading ${headings[i].tagName} ("${headings[i].textContent?.trim()}") skips after ${headings[i - 1].tagName}`,
        ).toBeLessThanOrEqual(1);
      }
    }
  });

  it("makes scrollable <pre class='ascii'> summaries keyboard-focusable labeled regions on Privacy and Terms (WCAG 2.1.1 / G202)", async () => {
    const cases = [
      { page: "Privacy.html", label: "Privacy summary" },
      { page: "Terms.html", label: "Terms summary" },
    ] as const;

    for (const { page, label } of cases) {
      const html = await readWebFile("public", page);
      const doc = parseDoc(html);

      const colHeaders = Array.from(doc.querySelectorAll(".col-header"));
      expect(colHeaders).toHaveLength(2);
      for (const h of colHeaders) {
        expect(h.tagName, `${page} .col-header must be an <h2>`).toBe("H2");
      }

      const pre = doc.querySelector("pre.ascii");
      expect(pre, `${page} must include pre.ascii`).not.toBeNull();
      expect(pre?.getAttribute("tabindex")).toBe("0");
      expect(pre?.getAttribute("role")).toBe("region");
      expect(pre?.getAttribute("aria-label")).toBe(label);
    }
  });

  it("defines off-screen-until-focus .skip-link styles in all static pages and dashboard-grug.css", async () => {
    const styleSources = [
      { name: "public/index.html", content: await readWebFile("public", "index.html") },
      { name: "public/Privacy.html", content: await readWebFile("public", "Privacy.html") },
      { name: "public/Terms.html", content: await readWebFile("public", "Terms.html") },
      { name: "src/routes/dashboard-grug.css", content: await readWebFile("src", "routes", "dashboard-grug.css") },
    ];

    for (const { name, content } of styleSources) {
      expect(content, `${name} must position .skip-link off-screen by default`).toMatch(
        /\.skip-link\s*\{[^}]*left\s*:\s*-9999px/s,
      );
      expect(content, `${name} must reveal .skip-link on :focus / :focus-visible`).toMatch(
        /\.skip-link:focus[\s\S]*?\.skip-link:focus-visible\s*\{[^}]*left\s*:\s*12px/s,
      );
    }
  });
});
