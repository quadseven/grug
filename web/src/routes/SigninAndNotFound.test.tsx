import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { Signin } from "./Signin";
import { NotFound } from "./NotFound";

// Unit tests for Signin and NotFound SPA routes anchored to WCAG 2.2:
// - SC 2.4.1 (Bypass Blocks): skip link targets #main-content.
// - SC 2.4.2 (Page Titled / G88 / F25): unique route document.title values.
// - SC 1.3.1 (Info and Relationships / ARIA11 / ARIA13): single <main>,
//   labeled Primary <nav>, and consistent <footer> with /privacy and /terms.

afterEach(() => {
  cleanup();
  document.title = "";
  vi.restoreAllMocks();
});

describe("Signin and NotFound PageShell semantics (WCAG 2.2 SC 2.4.1 / 2.4.2 / 1.3.1)", () => {
  it("renders Signin inside PageShell with skip link, Announcements region, single main, and unique title", () => {
    const originalLocation = window.location;
    let redirectedTo = "";
    Object.defineProperty(window, "location", {
      configurable: true,
      value: {
        ...originalLocation,
        get href() {
          return redirectedTo;
        },
        set href(v: string) {
          redirectedTo = v;
        },
      },
    });

    try {
      render(<Signin />);

      expect(document.title).toBe("Sign in - Grug");
      expect(redirectedTo).toContain("/api/v1/auth/github/login");

      const skipLink = screen.getByRole("link", { name: "Skip to main content" });
      expect(skipLink.getAttribute("href")).toBe("#main-content");

      const announcements = screen.getByRole("region", { name: "Announcements" });
      expect(within(announcements).getByRole("button", { name: "Pause scrolling ticker" })).toBeTruthy();

      expect(screen.getByRole("navigation", { name: "Primary" })).toBeTruthy();
      const mains = screen.getAllByRole("main");
      expect(mains).toHaveLength(1);
      expect(mains[0].id).toBe("main-content");
      expect(mains[0].getAttribute("tabindex")).toBe("-1");

      const footer = screen.getByRole("contentinfo");
      expect(within(footer).getByRole("link", { name: "Privacy" }).getAttribute("href")).toBe("/privacy");
      expect(within(footer).getByRole("link", { name: "Terms" }).getAttribute("href")).toBe("/terms");
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: originalLocation,
      });
    }
  });

  it("renders NotFound inside PageShell with skip link, single main, and unique title", () => {
    render(<NotFound />);

    expect(document.title).toBe("Page not found - Grug");

    const skipLink = screen.getByRole("link", { name: "Skip to main content" });
    expect(skipLink.getAttribute("href")).toBe("#main-content");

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
