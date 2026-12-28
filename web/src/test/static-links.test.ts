import { describe, expect, it } from "vitest";

// Static HTML link and button regression tests across web/public/index.html,
// web/public/Privacy.html, web/public/Terms.html, and web/public/_redirects.
//
// Contract sources:
// - web/public/_redirects: authoritative list of Cloudflare Pages routes and
//   SPA rewrites (/privacy, /terms, /signin, /dashboard, /admin, /Grug, /grug).
// - README.md & docs/SELF_HOST.md: README.md has no #self-hosting heading;
//   self-hosting links must target docs/SELF_HOST.md instead.
// - web/public/assets/ticker-controls.js: dynamically wires .tape-toggle
//   buttons; any other static <button> without a handler is a dead control.
// - README.md ("Quick start"): hosted instance is allowlist-gated and access is
//   requested by opening a GitHub issue; landing copy must not contradict this.
// - .github/workflows/web.deploy.yml: production smoke checks assert the raw
//   landing HTML contains href="/signin", quadseven/grug, and AGPL-3.0.

const fsModule = "node:fs";
const pathModule = "node:path";
const urlModule = "node:url";

const STATIC_PAGES = ["index.html", "Privacy.html", "Terms.html"] as const;
type StaticPage = (typeof STATIC_PAGES)[number];

const ROUTE_TO_PAGE: Record<string, StaticPage> = {
  "/": "index.html",
  "/index.html": "index.html",
  "/privacy": "Privacy.html",
  "/Privacy": "Privacy.html",
  "/Privacy.html": "Privacy.html",
  "/terms": "Terms.html",
  "/Terms": "Terms.html",
  "/Terms.html": "Terms.html",
};

async function getPublicDir(): Promise<string> {
  const { dirname, resolve } = await import(/* @vite-ignore */ pathModule);
  const { fileURLToPath } = await import(/* @vite-ignore */ urlModule);
  const here = dirname(fileURLToPath(import.meta.url));
  return resolve(here, "..", "..", "public");
}

async function readPublicFile(filename: string): Promise<string> {
  const { readFileSync } = await import(/* @vite-ignore */ fsModule);
  const { resolve } = await import(/* @vite-ignore */ pathModule);
  const publicDir = await getPublicDir();
  return readFileSync(resolve(publicDir, filename), "utf8");
}

async function publicFileExists(relativePath: string): Promise<boolean> {
  const { existsSync } = await import(/* @vite-ignore */ fsModule);
  const { resolve } = await import(/* @vite-ignore */ pathModule);
  const publicDir = await getPublicDir();
  const cleanPath = relativePath.replace(/^\/+/, "");
  return existsSync(resolve(publicDir, cleanPath));
}

function parseDoc(html: string): Document {
  return new DOMParser().parseFromString(html, "text/html");
}

function parseRedirectSources(redirectsContent: string): Set<string> {
  const routes = new Set<string>(["/"]);
  for (const rawLine of redirectsContent.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const match = line.match(/^(\S+)\s+(\S+)\s+(\d{3})$/);
    if (match) {
      routes.add(match[1]);
    }
  }
  return routes;
}

async function loadAllDocs(): Promise<Record<StaticPage, Document>> {
  const entries = await Promise.all(
    STATIC_PAGES.map(async (page) => [page, parseDoc(await readPublicFile(page))] as const),
  );
  return Object.fromEntries(entries) as Record<StaticPage, Document>;
}

describe("static HTML links, anchors, buttons, and CTAs", () => {
  it("resolves every in-page and cross-page fragment anchor to a real id", async () => {
    const docs = await loadAllDocs();

    for (const page of STATIC_PAGES) {
      const doc = docs[page];
      const anchors = Array.from(doc.querySelectorAll("a[href]"));
      expect(anchors.length, `${page} should contain anchor elements`).toBeGreaterThan(0);

      for (const anchor of anchors) {
        const href = (anchor.getAttribute("href") ?? "").trim();
        if (!href || href.startsWith("http://") || href.startsWith("https://") || href.startsWith("mailto:")) {
          continue;
        }

        if (href.startsWith("#")) {
          const targetId = href.slice(1);
          expect(targetId.length, `${page}: empty fragment href "${href}"`).toBeGreaterThan(0);
          expect(
            doc.getElementById(targetId),
            `${page}: in-page anchor "${href}" ("${anchor.textContent?.trim()}") targets missing id="${targetId}"`,
          ).not.toBeNull();
          continue;
        }

        const hashIndex = href.indexOf("#");
        if (hashIndex !== -1) {
          const routePart = href.slice(0, hashIndex) || "/";
          const targetId = href.slice(hashIndex + 1);
          const targetPage = ROUTE_TO_PAGE[routePart];
          expect(
            targetPage,
            `${page}: cross-page anchor "${href}" points to unknown static page route "${routePart}"`,
          ).toBeDefined();
          expect(targetId.length, `${page}: empty fragment in "${href}"`).toBeGreaterThan(0);
          expect(
            docs[targetPage].getElementById(targetId),
            `${page}: cross-page anchor "${href}" ("${anchor.textContent?.trim()}") targets missing id="${targetId}" on ${targetPage}`,
          ).not.toBeNull();
        }
      }
    }
  });

  it("resolves every internal route to web/public/_redirects or an existing static file", async () => {
    const docs = await loadAllDocs();
    const redirectRoutes = parseRedirectSources(await readPublicFile("_redirects"));

    for (const page of STATIC_PAGES) {
      const doc = docs[page];
      const anchors = Array.from(doc.querySelectorAll("a[href]"));

      for (const anchor of anchors) {
        const href = (anchor.getAttribute("href") ?? "").trim();
        if (
          !href ||
          href.startsWith("#") ||
          href.startsWith("http://") ||
          href.startsWith("https://") ||
          href.startsWith("mailto:")
        ) {
          continue;
        }

        const routeOnly = href.split("#", 1)[0].split("?", 1)[0];
        if (!routeOnly) continue;

        const isRedirectRoute = redirectRoutes.has(routeOnly);
        const isStaticFile = await publicFileExists(routeOnly);
        expect(
          isRedirectRoute || isStaticFile,
          `${page}: internal route "${href}" (resolved path "${routeOnly}") does not match _redirects or a file in web/public/`,
        ).toBe(true);
      }
    }
  });

  it("contains no broken #self-hosting links on any static page", async () => {
    const docs = await loadAllDocs();

    for (const page of STATIC_PAGES) {
      const doc = docs[page];
      const anchors = Array.from(doc.querySelectorAll("a[href]"));
      for (const anchor of anchors) {
        const href = (anchor.getAttribute("href") ?? "").trim();
        expect(
          href.toLowerCase(),
          `${page}: link "${href}" uses nonexistent #self-hosting anchor`,
        ).not.toContain("#self-hosting");
      }
    }
  });

  it("contains no self-referencing section links", async () => {
    const docs = await loadAllDocs();

    for (const page of STATIC_PAGES) {
      const doc = docs[page];
      const inPageAnchors = Array.from(doc.querySelectorAll('a[href^="#"]'));
      for (const anchor of inPageAnchors) {
        const href = (anchor.getAttribute("href") ?? "").trim();
        const targetId = href.slice(1);
        if (!targetId) continue;

        const targetEl = doc.getElementById(targetId);
        if (!targetEl) continue;

        expect(
          targetEl.contains(anchor),
          `${page}: anchor "${href}" ("${anchor.textContent?.trim()}") is nested inside its own target #${targetId}`,
        ).toBe(false);
      }
    }
  });

  it("contains no handlerless <button> elements", async () => {
    const docs = await loadAllDocs();

    for (const page of STATIC_PAGES) {
      const doc = docs[page];
      const hasTickerScript = Boolean(
        doc.querySelector('script[src="/assets/ticker-controls.js"]'),
      );
      const buttons = Array.from(doc.querySelectorAll("button"));

      for (const button of buttons) {
        const hasInlineHandler = Boolean(button.getAttribute("onclick")?.trim());
        const isFormSubmit =
          Boolean(button.closest("form")) &&
          (button.getAttribute("type") ?? "submit").toLowerCase() !== "button";
        const isTickerControl =
          hasTickerScript && button.classList.contains("tape-toggle");

        expect(
          hasInlineHandler || isFormSubmit || isTickerControl,
          `${page}: <button class="${button.className}"> ("${button.textContent?.trim()}") has no wired handler`,
        ).toBe(true);
      }
    }
  });

  it("contains no duplicate adjacent CTA URLs", async () => {
    const docs = await loadAllDocs();

    for (const page of STATIC_PAGES) {
      const doc = docs[page];
      const btnAnchors = Array.from(doc.querySelectorAll("a.btn[href]"));
      const byParent = new Map<Element, Element[]>();

      for (const anchor of btnAnchors) {
        const parent = anchor.parentElement;
        if (!parent) continue;
        const list = byParent.get(parent) ?? [];
        list.push(anchor);
        byParent.set(parent, list);
      }

      for (const group of byParent.values()) {
        if (group.length < 2) continue;
        for (let i = 1; i < group.length; i += 1) {
          const prevHref = (group[i - 1].getAttribute("href") ?? "").trim();
          const currHref = (group[i].getAttribute("href") ?? "").trim();
          expect(
            currHref,
            `${page}: adjacent CTAs ("${group[i - 1].textContent?.trim()}" and "${group[i].textContent?.trim()}") share duplicate URL "${currHref}"`,
          ).not.toBe(prevHref);
        }
      }
    }
  });

  it("aligns landing hosted access copy with README.md allowlist policy", async () => {
    // Contract source: README.md ("Quick start") and web/public/index.html hero
    // state that hosted access is allowlist-gated via a GitHub issue.
    const html = await readPublicFile("index.html");
    const doc = parseDoc(html);

    expect(html.toLowerCase()).not.toContain("not a signup, not a waitlist, not a product");
    expect(html.toLowerCase()).not.toContain("invite-only");

    const freeSection = doc.getElementById("free");
    expect(freeSection, "index.html must contain #free section").not.toBeNull();

    const tiers = Array.from(freeSection!.querySelectorAll(".tier"));
    const privateCaveCard = tiers.find((tier) =>
      tier.querySelector(".name")?.textContent?.trim() === "This cave",
    );
    expect(privateCaveCard, '#free section must contain "This cave" card').toBeDefined();

    const cardText = (privateCaveCard!.textContent ?? "").toLowerCase();
    expect(cardText).toContain("allowlist");
    expect(cardText).toContain("github issue");

    const howToRunLink = privateCaveCard!.querySelector("a.pick[href]");
    const howToRunHref = howToRunLink?.getAttribute("href") ?? "";
    expect(howToRunHref).toContain("quadseven/grug");
    expect(howToRunHref.endsWith("/docs/SELF_HOST.md")).toBe(true);
  });

  it("preserves web.deploy.yml production smoke-test strings in index.html", async () => {
    // Contract source: .github/workflows/web.deploy.yml step "02b. Build smoke
    // endpoints for the configured domain" asserts these substrings on `/`.
    const html = await readPublicFile("index.html");

    expect(html).toContain('href="/signin"');
    expect(html).toContain("quadseven/grug");
    expect(html).toContain("AGPL-3.0");
  });
});
