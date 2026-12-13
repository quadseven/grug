import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { PageShell } from "./PageShell";

// Unit tests for PageShell anchored to WCAG 2.2:
// - SC 2.4.1 (Bypass Blocks): first focusable child inside .grug-dash is the
//   skip link targeting #main-content.
// - SC 2.4.2 (Page Titled / G88): updates document.title on mount and change.
// - SC 1.3.1 (Info and Relationships / ARIA11 / ARIA13): exposes labeled
//   Announcements region (when ticker is present), banner, Primary navigation,
//   single focusable <main id="main-content" tabIndex={-1}>, and contentinfo
//   footer with consistent /privacy and /terms links.

afterEach(() => {
  cleanup();
  localStorage.clear();
  document.title = "";
});

describe("PageShell (WCAG 2.2 SC 2.4.1 / 2.4.2 / 1.3.1 / ARIA11 / ARIA13)", () => {
  it("renders skip link first, updates document.title, and exposes required landmarks and footer links", () => {
    const { container } = render(
      <PageShell
        title="Sign in - Grug"
        navItems={
          <>
            <a href="/">Home</a>
            <a href="https://github.com/quadseven/grug">Docs</a>
          </>
        }
        footerNote="Grug guard your cave."
      >
        <h1>Sign in</h1>
      </PageShell>,
    );

    expect(document.title).toBe("Sign in - Grug");

    const root = container.querySelector(".grug-dash");
    expect(root).not.toBeNull();

    // SC 2.4.1: skip link must be the first focusable element inside .grug-dash.
    const focusables = root!.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    );
    expect(focusables.length).toBeGreaterThan(0);
    expect(focusables[0].tagName).toBe("A");
    expect(focusables[0].className).toContain("skip-link");
    expect(focusables[0].getAttribute("href")).toBe("#main-content");
    expect(focusables[0].textContent?.trim()).toBe("Skip to main content");

    // ARIA11 / ARIA13 landmarks.
    expect(screen.queryByRole("region", { name: "Announcements" })).toBeNull();
    const banner = screen.getByRole("banner");
    const primaryNav = within(banner).getByRole("navigation", { name: "Primary" });
    expect(within(primaryNav).getByRole("link", { name: "Home" })).toBeTruthy();

    const mains = screen.getAllByRole("main");
    expect(mains).toHaveLength(1);
    expect(mains[0].id).toBe("main-content");
    expect(mains[0].getAttribute("tabindex")).toBe("-1");
    expect(within(mains[0]).getByRole("heading", { level: 1, name: "Sign in" })).toBeTruthy();

    const footer = screen.getByRole("contentinfo");
    expect(within(footer).getByRole("link", { name: "Privacy" }).getAttribute("href")).toBe("/privacy");
    expect(within(footer).getByRole("link", { name: "Terms" }).getAttribute("href")).toBe("/terms");
    expect(footer.textContent).toContain("Grug guard your cave.");
  });

  it("wraps optional TickerTape in an Announcements region and preserves Pause/Play and onTapeDismiss", () => {
    const onDismiss = vi.fn();
    render(
      <PageShell
        title="Dashboard - Grug"
        tapeItems={["GRUG GUARD THIS REPO."]}
        onTapeDismiss={onDismiss}
        navItems={<a href="/">Home</a>}
        userChip={<div className="userchip">@operator</div>}
        footerNote="Grug satisfied."
      >
        <p>Body</p>
      </PageShell>,
    );

    const announcements = screen.getByRole("region", { name: "Announcements" });
    expect(announcements.getAttribute("aria-hidden")).toBeNull();
    expect(within(announcements).getByText("GRUG GUARD THIS REPO.")).toBeTruthy();
    expect(within(announcements).getByRole("button", { name: "Pause scrolling ticker" })).toBeTruthy();

    const dismissBtn = within(announcements).getByRole("button", { name: "Dismiss announcement ticker" });
    fireEvent.click(dismissBtn);
    expect(onDismiss).toHaveBeenCalledTimes(1);

    expect(screen.getByText("@operator")).toBeTruthy();
  });
});
