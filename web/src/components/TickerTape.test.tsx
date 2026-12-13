import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { TAPE_PAUSED_STORAGE_KEY, TickerTape } from "./TickerTape";

// Unit tests for TickerTape anchored to WCAG 2.2 SC 2.2.2 (Pause, Stop, Hide;
// Techniques G4, G186), SC 2.3.3 (prefers-reduced-motion), and SC 2.5.8
// (dismiss control accessible name alongside the pause/play toggle).

const SAMPLE_ITEMS = ["GRUG GUARD THIS REPO.", "NO YAML IN CAVE."] as const;

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("TickerTape (WCAG 2.2 SC 2.2.2 / G4 / G186)", () => {
  it("renders ticker items and a native Pause button with aria-pressed='false' by default", () => {
    const { container } = render(<TickerTape items={SAMPLE_ITEMS} />);

    const tape = container.querySelector(".tape");
    expect(tape).not.toBeNull();
    expect(tape?.classList.contains("paused")).toBe(false);
    expect(screen.getByText("GRUG GUARD THIS REPO.")).toBeTruthy();

    const toggle = screen.getByRole("button", { name: "Pause scrolling ticker" });
    expect(toggle.tagName).toBe("BUTTON");
    expect(toggle.getAttribute("type")).toBe("button");
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    expect(screen.queryByRole("button", { name: "Dismiss announcement ticker" })).toBeNull();
  });

  it("toggles paused state, updates aria-pressed and accessible name, and persists to localStorage", () => {
    const { container } = render(<TickerTape items={SAMPLE_ITEMS} />);

    const toggle = screen.getByRole("button", { name: "Pause scrolling ticker" });
    fireEvent.click(toggle);

    expect(container.querySelector(".tape")?.classList.contains("paused")).toBe(true);
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    expect(toggle.getAttribute("aria-label")).toBe("Play scrolling ticker");
    expect(localStorage.getItem(TAPE_PAUSED_STORAGE_KEY)).toBe("1");

    fireEvent.click(toggle);

    expect(container.querySelector(".tape")?.classList.contains("paused")).toBe(false);
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    expect(toggle.getAttribute("aria-label")).toBe("Pause scrolling ticker");
    expect(localStorage.getItem(TAPE_PAUSED_STORAGE_KEY)).toBe("0");
  });

  it("honors persisted grug_tape_paused='1' immediately on initial render", () => {
    localStorage.setItem(TAPE_PAUSED_STORAGE_KEY, "1");
    const { container } = render(<TickerTape items={SAMPLE_ITEMS} />);

    expect(container.querySelector(".tape")?.classList.contains("paused")).toBe(true);
    const toggle = screen.getByRole("button", { name: "Play scrolling ticker" });
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
  });

  it("starts paused when prefers-reduced-motion: reduce matches and no storage override exists", () => {
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query: string) => ({
        matches: query === "(prefers-reduced-motion: reduce)",
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    );

    const { container } = render(<TickerTape items={SAMPLE_ITEMS} />);

    expect(container.querySelector(".tape")?.classList.contains("paused")).toBe(true);
    const toggle = screen.getByRole("button", { name: "Play scrolling ticker" });
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
  });

  it("does not throw when localStorage reads or writes fail in private browsing", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("SecurityError", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("QuotaExceededError", "QuotaExceededError");
    });

    const { container } = render(<TickerTape items={SAMPLE_ITEMS} />);
    const toggle = screen.getByRole("button", { name: "Pause scrolling ticker" });

    expect(() => fireEvent.click(toggle)).not.toThrow();
    expect(container.querySelector(".tape")?.classList.contains("paused")).toBe(true);
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
  });

  it("renders an accessible Dismiss button alongside Pause/Play when onDismiss is provided", () => {
    const onDismiss = vi.fn();
    render(<TickerTape items={SAMPLE_ITEMS} onDismiss={onDismiss} />);

    expect(screen.getByRole("button", { name: "Pause scrolling ticker" })).toBeTruthy();
    const dismiss = screen.getByRole("button", { name: "Dismiss announcement ticker" });
    expect(dismiss.tagName).toBe("BUTTON");
    expect(dismiss.getAttribute("type")).toBe("button");

    fireEvent.click(dismiss);
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });
});
