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
});
