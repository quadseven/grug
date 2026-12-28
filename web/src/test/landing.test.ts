import { describe, expect, it } from "vitest";

// Landing page contract tests for web/public/index.html.
// Expectations come from README.md (product purpose, audience, self-host and
// allowlist rules) and the landing hero requirements: plain-English hero with
// no runtime headline override, valid SEO/social metadata, honest above-the-fold
// CTAs, and single-line mobile header controls.

const fsModule = "node:fs";
const pathModule = "node:path";
const urlModule = "node:url";

async function loadLandingHtml(): Promise<string> {
  const { readFileSync } = await import(/* @vite-ignore */ fsModule);
  const { dirname, resolve } = await import(/* @vite-ignore */ pathModule);
  const { fileURLToPath } = await import(/* @vite-ignore */ urlModule);
  const here = dirname(fileURLToPath(import.meta.url));
  const htmlPath = resolve(here, "..", "..", "public", "index.html");
  return readFileSync(htmlPath, "utf8");
}

function parseLandingDocument(html: string): Document {
  return new DOMParser().parseFromString(html, "text/html");
}

describe("static landing page (web/public/index.html)", () => {
  it("declares plain-English title, description, Open Graph, and Twitter metadata", async () => {
    const doc = parseLandingDocument(await loadLandingHtml());
    const title = doc.querySelector("head title")?.textContent?.trim() ?? "";

    expect(title).toBe("Grug — Review every PR before it merges");
    expect(title.toLowerCase()).not.toContain("grug crush");

    const metaByName = (name: string) =>
      doc.querySelector(`head meta[name="${name}"]`)?.getAttribute("content")?.trim() ?? "";
    const metaByProp = (prop: string) =>
      doc.querySelector(`head meta[property="${prop}"]`)?.getAttribute("content")?.trim() ?? "";

    expect(metaByName("description")).toMatch(/GitHub App/i);
    expect(metaByName("description")).toMatch(/teams and agent fleets/i);
    expect(metaByProp("og:title")).toBe(title);
    expect(metaByProp("og:description")).toBe(metaByName("description"));
    expect(metaByProp("og:type")).toBe("website");
    expect(metaByProp("og:url")).toBe("https://grug.lol/");
    expect(metaByName("twitter:card")).toBe("summary");
  });

  it("renders a plain static hero headline and never overwrites h1.headline in inline scripts", async () => {
    const html = await loadLandingHtml();
    const doc = parseLandingDocument(html);

    const h1Text = (doc.querySelector("h1.headline")?.textContent ?? "").replace(/\s+/g, " ").trim();
    expect(h1Text).toBe("Review every PR before it merges.");

    const scripts = Array.from(doc.querySelectorAll("script"))
      .map((s) => s.textContent ?? "")
      .join("\n");
    expect(scripts).not.toContain("h1.headline");
    expect(scripts).not.toContain("Grug see bug.");
  });

  it("explains purpose, target users, and response format in .lede", async () => {
    const doc = parseLandingDocument(await loadLandingHtml());
    const lede = (doc.querySelector(".lede")?.textContent ?? "").replace(/\s+/g, " ").trim();

    expect(lede).toMatch(/open-source GitHub App/i);
    expect(lede).toMatch(/teams and agent fleets/i);
    expect(lede).toMatch(/plan, code, and security/i);
    expect(lede).toMatch(/Check Runs/i);
    expect(lede).toMatch(/inline review comments/i);
    expect(doc.querySelector(".lede .grug-speak")).toBeNull();
  });

  it("wires honest header and hero CTAs plus explicit AGPL-3.0 self-host and allowlist summary", async () => {
    const doc = parseLandingDocument(await loadLandingHtml());

    const headerButtons = Array.from(doc.querySelectorAll("header.nav a.btn"));
    expect(headerButtons).toHaveLength(2);
    expect(headerButtons[0].getAttribute("href")).toBe("/signin");
    expect(headerButtons[0].textContent?.replace(/\s+/g, " ").trim()).toMatch(/allowlist sign in/i);
    expect(headerButtons[1].getAttribute("href")).toBe(
      "https://github.com/quadseven/grug/blob/HEAD/docs/SELF_HOST.md",
    );
    expect(headerButtons[1].textContent?.replace(/\s+/g, " ").trim()).toMatch(/self-host/i);

    const heroButtons = Array.from(doc.querySelectorAll(".hero-cta a.btn"));
    expect(heroButtons).toHaveLength(2);
    expect(heroButtons[0].getAttribute("href")).toBe(
      "https://github.com/quadseven/grug/blob/HEAD/docs/SELF_HOST.md",
    );
    expect(heroButtons[1].getAttribute("href")).toBe(
      "https://github.com/quadseven/grug#quick-start",
    );

    const heroMeta = (doc.querySelector(".hero-meta")?.textContent ?? "").replace(/\s+/g, " ").trim();
    const accessNote = (doc.querySelector(".hero-access-note")?.textContent ?? "")
      .replace(/\s+/g, " ")
      .trim();
    expect(heroMeta).toMatch(/AGPL-3\.0/);
    expect(heroMeta).toMatch(/\$0/);
    expect(accessNote).toMatch(/allowlist/i);
  });

  it("prevents button and .grug-speak wrapping and tightens mobile header controls", async () => {
    const doc = parseLandingDocument(await loadLandingHtml());
    const css = Array.from(doc.querySelectorAll("style"))
      .map((s) => s.textContent ?? "")
      .join("\n");

    expect(css).toMatch(/\.btn\{[^}]*white-space:\s*nowrap/s);
    expect(css).toMatch(/\.lede\s+\.grug-speak\{[^}]*white-space:\s*nowrap/s);
    const mobileBlock = css.match(/@media\s*\(max-width:\s*640px\)\{([\s\S]*?)\n\s*\}/)?.[1] ?? "";
    expect(mobileBlock).toMatch(/header\.nav\s+\.btn\{[^}]*padding:/);
  });

  it("omits prototype edit-mode scripts, invented version tags, and unbuilt claims", async () => {
    // Source: web/src/routes/Dashboard.tsx (NO LIES policy) and README.md
    // (shipped capabilities and optional .grug.yaml config).
    const html = await loadLandingHtml();

    for (const forbidden of [
      "EDITMODE-BEGIN",
      "TWEAKS",
      "v0.7.0",
      "grug.config.ts",
      "Five Grugs",
      "#skills",
      "#dashboard",
      "Five caveman personas",
      "window.parent.postMessage",
    ]) {
      expect(html).not.toContain(forbidden);
    }

    const doc = parseLandingDocument(html);
    expect(doc.querySelector("#skills")).toBeNull();
    expect(doc.querySelector("#dashboard")).toBeNull();
    expect(doc.querySelector(".grug-quotes")).toBeNull();
    expect(doc.querySelector(".manifesto")).toBeNull();
    expect(doc.querySelector(".eyebrow")?.textContent?.trim()).toBe("Open-source GitHub App");
  });

  it("lists all 8 shipped personas grouped by default-on and opt-in status", async () => {
    // Source: services/_shared/personas/registry.py (REGISTRY enabled_default)
    // and services/_shared/personas/tribe.py (canonical persona names).
    const doc = parseLandingDocument(await loadLandingHtml());
    const personasSection = doc.querySelector("#personas");
    expect(personasSection).not.toBeNull();

    const defaultOnNames = Array.from(
      doc.querySelectorAll('#personas [data-group="default-on"] .proster h4'),
    ).map((el) => el.textContent?.trim());
    const optInNames = Array.from(
      doc.querySelectorAll('#personas [data-group="opt-in"] .proster h4'),
    ).map((el) => el.textContent?.trim());

    expect(defaultOnNames).toEqual(["Chief", "Elder", "Guard", "Teller", "Haunt"]);
    expect(optInNames).toEqual(["Smasher", "Totem", "Drum"]);

    const allNames = [...defaultOnNames, ...optInNames];
    expect(allNames).toHaveLength(8);
    expect(personasSection?.textContent).not.toContain("SOON");
    expect(personasSection?.textContent).not.toContain("BYOG");
  });

  it("renders an internally consistent hero check-run preview with Smasher as warn", async () => {
    // Source: services/_shared/personas/tribe.py (canonical Grug - <Persona>
    // check-run names) and services/_shared/personas/registry.py (smasher
    // blocking_flag=None, never blocking).
    const doc = parseLandingDocument(await loadLandingHtml());
    const card = doc.querySelector(".dor-card");
    expect(card).not.toBeNull();

    const rows = Array.from(card?.querySelectorAll("tbody tr") ?? []);
    expect(rows).toHaveLength(5);

    const checkNames = rows.map((row) => row.querySelector("td.k b")?.textContent?.trim());
    expect(checkNames).toEqual([
      "Grug - Chief",
      "Grug - Elder",
      "Grug - Guard",
      "Grug - Teller",
      "Grug - Smasher",
    ]);

    const blockCount = rows.filter((row) => row.querySelector(".tag.block")).length;
    const warnCount = rows.filter((row) => row.querySelector(".tag.warn")).length;
    const passCount = rows.filter((row) => row.querySelector(".tag.ok")).length;

    expect(blockCount).toBe(2);
    expect(warnCount).toBe(1);
    expect(passCount).toBe(2);

    const titleText = card?.querySelector(".dor-title .dor-heading")?.textContent?.replace(/\s+/g, " ").trim();
    const statText = card?.querySelector(".dor-title .stat")?.textContent?.replace(/\s+/g, " ").trim();
    expect(titleText).toBe(`Grug · ${blockCount} of ${rows.length} checks blocking`);
    expect(statText).toBe(`${passCount} pass · ${warnCount} warn · ${blockCount} block`);

    const smasherRow = rows.find((row) => row.querySelector("td.k b")?.textContent?.trim() === "Grug - Smasher");
    expect(smasherRow?.querySelector(".tag.warn")).not.toBeNull();
    expect(smasherRow?.querySelector(".tag.block")).toBeNull();
  });

  it("resolves every header and footer in-page anchor to an existing section", async () => {
    const doc = parseLandingDocument(await loadLandingHtml());
    const anchors = Array.from(
      doc.querySelectorAll('header a[href^="#"], footer a[href^="#"]'),
    );
    expect(anchors.length).toBeGreaterThan(0);

    for (const anchor of anchors) {
      const href = anchor.getAttribute("href") ?? "";
      const targetId = href.slice(1);
      expect(targetId.length).toBeGreaterThan(0);
      expect(doc.getElementById(targetId), `missing target for ${href}`).not.toBeNull();
    }
  });

  it("styles #free as a two-column framed .tier-grid with plus-prefixed lists and clean mobile stacking", async () => {
    // Source: #free section layout contract — two equal desktop columns in a
    // framed .tier-grid, monospace plus-prefixed feature lists, and stacked
    // mobile cards with no stray right border or last-child bottom border.
    const doc = parseLandingDocument(await loadLandingHtml());
    const css = Array.from(doc.querySelectorAll("style"))
      .map((s) => s.textContent ?? "")
      .join("\n");

    const tiers = Array.from(doc.querySelectorAll("#free .tier-grid > .tier"));
    expect(tiers).toHaveLength(2);
    for (const tier of tiers) {
      expect(tier.querySelectorAll("ul > li").length).toBeGreaterThanOrEqual(4);
      expect(tier.querySelector("a.btn.pick")).not.toBeNull();
    }

    expect(css).toMatch(/\.tier-grid\{[^}]*grid-template-columns:\s*repeat\(2,\s*1fr\)/s);
    expect(css).toMatch(/\.tier\s+ul\{[^}]*font-family:\s*'JetBrains Mono'/s);
    expect(css).toMatch(/\.tier\s+ul\s+li::before\{[^}]*content:\s*"\+"/s);
    expect(css).not.toMatch(/\.tier:nth-child\((odd|even)\)/);

    const tabletBlock = css.match(/@media\s*\(max-width:\s*760px\)\{([\s\S]*?)\n\s*\}/)?.[1] ?? "";
    expect(tabletBlock).toMatch(/\.tier-grid\{[^}]*grid-template-columns:\s*1fr/);
    expect(tabletBlock).toMatch(/\.tier\{[^}]*border-right:\s*none[^}]*border-bottom:\s*2px solid/);
    expect(tabletBlock).toMatch(/\.tier:last-child\{[^}]*border-bottom:\s*none/);

    const mobileBlock = css.match(/@media\s*\(max-width:\s*640px\)\{([\s\S]*?)\n\s*\}/)?.[1] ?? "";
    expect(mobileBlock).toMatch(/\.pricing\{[^}]*margin:\s*0 -16px/);
  });

  it("uses a responsive .cta-grid on the bottom CTA strip that stacks to one column under 760px", async () => {
    // Source: web/public/Privacy.html (.cta-grid pattern switching from
    // 1fr auto to 1fr on narrow viewports so mobile headings stay full-width).
    const doc = parseLandingDocument(await loadLandingHtml());
    const css = Array.from(doc.querySelectorAll("style"))
      .map((s) => s.textContent ?? "")
      .join("\n");

    const ctaContainer = doc.querySelector("main section:last-of-type > .cta-grid");
    expect(ctaContainer).not.toBeNull();
    expect(ctaContainer?.getAttribute("style")).toBeNull();
    expect(ctaContainer?.querySelector("h2")?.textContent?.replace(/\s+/g, " ").trim()).toMatch(
      /Stop merging half-baked PRs\./,
    );
    expect(ctaContainer?.querySelectorAll("a.btn")).toHaveLength(2);

    expect(css).toMatch(/\.cta-grid\{[^}]*grid-template-columns:\s*1fr auto/);
    const tabletBlock = css.match(/@media\s*\(max-width:\s*760px\)\{([\s\S]*?)\n\s*\}/)?.[1] ?? "";
    expect(tabletBlock).toMatch(/\.cta-grid\{[^}]*grid-template-columns:\s*1fr/);
  });

  it("loads WebP assets with async decoding, eager high-priority hero, and lazy below-the-fold portraits", async () => {
    // Source: static page image optimization contract — index.html, Privacy.html,
    // and Terms.html reference existing .webp files under web/public/ with
    // decoding="async"; above-the-fold brand mark and hero stay eager with
    // fetchpriority="high" on .grug-img; all 8 below-the-fold .persona-portrait
    // images set loading="lazy"; Admin.tsx matches Dashboard.tsx and PageShell.tsx
    // by using /assets/thumb/grug-angry.webp with decoding="async".
    const { existsSync, readFileSync } = await import(/* @vite-ignore */ fsModule);
    const { dirname, resolve } = await import(/* @vite-ignore */ pathModule);
    const { fileURLToPath } = await import(/* @vite-ignore */ urlModule);
    const here = dirname(fileURLToPath(import.meta.url));
    const publicDir = resolve(here, "..", "..", "public");

    for (const page of ["index.html", "Privacy.html", "Terms.html"]) {
      const html = readFileSync(resolve(publicDir, page), "utf8");
      const doc = parseLandingDocument(html);
      const imgs = Array.from(doc.querySelectorAll("img"));
      expect(imgs.length, `${page} should contain at least one img`).toBeGreaterThan(0);

      for (const img of imgs) {
        const src = img.getAttribute("src") ?? "";
        expect(src, `${page} img src should be a .webp asset`).toMatch(/\.webp$/);
        const assetPath = resolve(publicDir, src.replace(/^\/+/, ""));
        expect(existsSync(assetPath), `${page} references missing asset ${src}`).toBe(true);
        expect(img.getAttribute("decoding"), `${page} img ${src} should set decoding="async"`).toBe("async");
      }

      const brandImg = doc.querySelector(".brand-mark img");
      expect(brandImg, `${page} should include .brand-mark img`).not.toBeNull();
      expect(brandImg?.getAttribute("src")).toBe("assets/thumb/grug-angry.webp");
      expect(brandImg?.getAttribute("loading")).toBeNull();
    }

    const landingDoc = parseLandingDocument(await loadLandingHtml());
    const heroImg = landingDoc.querySelector("img.grug-img");
    expect(heroImg).not.toBeNull();
    expect(heroImg?.getAttribute("src")).toBe("assets/grug-clean.webp");
    expect(heroImg?.getAttribute("fetchpriority")).toBe("high");
    expect(heroImg?.getAttribute("loading")).toBeNull();

    const portraits = Array.from(landingDoc.querySelectorAll("img.persona-portrait"));
    expect(portraits).toHaveLength(8);
    for (const portrait of portraits) {
      expect(portrait.getAttribute("src")).toMatch(/^assets\/thumb\/[^/]+\.webp$/);
      expect(portrait.getAttribute("loading")).toBe("lazy");
      expect(portrait.getAttribute("decoding")).toBe("async");
    }

    const adminSource = readFileSync(resolve(here, "..", "routes", "Admin.tsx"), "utf8");
    expect(adminSource).toContain('src="/assets/thumb/grug-angry.webp"');
    expect(adminSource).toMatch(/<img[^>]*src="\/assets\/thumb\/grug-angry\.webp"[^>]*decoding="async"/);
    expect(adminSource).not.toContain("/assets/grug-angry.png");
  });
});
