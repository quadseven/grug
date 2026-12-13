import { afterEach, describe, expect, it } from "vitest";
import { cleanup, renderHook } from "@testing-library/react";
import { useDocumentTitle } from "./useDocumentTitle";

// Unit tests for useDocumentTitle anchored to WCAG 2.2 SC 2.4.2 (Page Titled,
// Technique G88, Failure F25): each SPA route and active view must expose a
// unique, descriptive document.title.

afterEach(() => {
  cleanup();
  document.title = "";
});

describe("useDocumentTitle (WCAG 2.2 SC 2.4.2 / G88)", () => {
  it("sets document.title on mount and updates it when the title argument changes", () => {
    const { rerender } = renderHook(({ title }) => useDocumentTitle(title), {
      initialProps: { title: "Dashboard - Grug" },
    });
    expect(document.title).toBe("Dashboard - Grug");

    rerender({ title: "Personas - Dashboard - Grug" });
    expect(document.title).toBe("Personas - Dashboard - Grug");
  });
});
