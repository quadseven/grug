import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Unit tests for web/src/rum.ts lazy-loaded browser RUM initialization.
// Expectations come from Spec 0013 (RumInstrumentation canonical service
// tag "grug-web", replay/tracking defaults, and missing-credential no-op)
// and #1208 (off-by-default VITE_GRUG_DATADOG_ENABLED build-time switch).

async function flushAsync(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 0));
}

describe("initRum (web/src/rum.ts)", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it("skips loading the SDK when VITE_GRUG_DATADOG_ENABLED is unset or false", async () => {
    const initSpy = vi.fn();
    let importCalls = 0;
    vi.doMock("@datadog/browser-rum", () => {
      importCalls += 1;
      return { datadogRum: { init: initSpy } };
    });

    const infoSpy = vi.spyOn(console, "info").mockImplementation(() => {});
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});

    const { initRum } = await import("../rum");

    // Default (unset)
    vi.stubEnv("VITE_GRUG_DATADOG_ENABLED", "");
    vi.stubEnv("VITE_DD_RUM_APPLICATION_ID", "app-123");
    vi.stubEnv("VITE_DD_RUM_CLIENT_TOKEN", "pub-456");
    expect(initRum()).toBeUndefined();
    await flushAsync();
    expect(importCalls).toBe(0);
    expect(initSpy).not.toHaveBeenCalled();

    // Explicit false
    vi.stubEnv("VITE_GRUG_DATADOG_ENABLED", "false");
    expect(initRum()).toBeUndefined();
    await flushAsync();
    expect(importCalls).toBe(0);
    expect(initSpy).not.toHaveBeenCalled();
    expect(infoSpy).not.toHaveBeenCalled();
    expect(warnSpy).not.toHaveBeenCalled();
  });

  it("logs an info breadcrumb and skips loading the SDK when enabled without credentials", async () => {
    const initSpy = vi.fn();
    let importCalls = 0;
    vi.doMock("@datadog/browser-rum", () => {
      importCalls += 1;
      return { datadogRum: { init: initSpy } };
    });

    const infoSpy = vi.spyOn(console, "info").mockImplementation(() => {});
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});

    vi.stubEnv("VITE_GRUG_DATADOG_ENABLED", "true");
    vi.stubEnv("VITE_DD_RUM_APPLICATION_ID", "");
    vi.stubEnv("VITE_DD_RUM_CLIENT_TOKEN", "");

    const { initRum } = await import("../rum");
    expect(initRum()).toBeUndefined();
    await flushAsync();

    expect(importCalls).toBe(0);
    expect(initSpy).not.toHaveBeenCalled();
    expect(infoSpy).toHaveBeenCalledWith(
      "[rum] init skipped — missing VITE_DD_RUM_APPLICATION_ID or VITE_DD_RUM_CLIENT_TOKEN",
    );
    expect(warnSpy).not.toHaveBeenCalled();
  });

  it("dynamically imports the SDK and initializes it with canonical config when enabled with credentials", async () => {
    const initSpy = vi.fn();
    let importCalls = 0;
    vi.doMock("@datadog/browser-rum", () => {
      importCalls += 1;
      return { datadogRum: { init: initSpy } };
    });

    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});

    vi.stubEnv("VITE_GRUG_DATADOG_ENABLED", "true");
    vi.stubEnv("VITE_DD_RUM_APPLICATION_ID", "app-123");
    vi.stubEnv("VITE_DD_RUM_CLIENT_TOKEN", "pub-456");
    vi.stubEnv("VITE_DD_RUM_ENV", "prod");
    vi.stubEnv("VITE_DD_RUM_VERSION", "abc1234");

    const { initRum } = await import("../rum");
    const result = initRum();
    expect(result).toBeUndefined();

    await vi.waitFor(() => {
      expect(initSpy).toHaveBeenCalledTimes(1);
    });

    expect(importCalls).toBe(1);
    expect(initSpy).toHaveBeenCalledWith({
      applicationId: "app-123",
      clientToken: "pub-456",
      site: "datadoghq.com",
      service: "grug-web",
      env: "prod",
      version: "abc1234",
      sessionSampleRate: 100,
      sessionReplaySampleRate: 100,
      defaultPrivacyLevel: "mask-user-input",
      trackUserInteractions: true,
      trackResources: true,
      trackLongTasks: true,
    });
    expect(warnSpy).not.toHaveBeenCalled();
  });

  it("handles dynamic import failure gracefully without throwing an unhandled rejection", async () => {
    const loadError = new Error("chunk blocked");
    vi.doMock("@datadog/browser-rum", () => {
      throw loadError;
    });

    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});

    vi.stubEnv("VITE_GRUG_DATADOG_ENABLED", "true");
    vi.stubEnv("VITE_DD_RUM_APPLICATION_ID", "app-123");
    vi.stubEnv("VITE_DD_RUM_CLIENT_TOKEN", "pub-456");

    const { initRum } = await import("../rum");
    expect(() => initRum()).not.toThrow();

    await vi.waitFor(() => {
      expect(warnSpy).toHaveBeenCalledTimes(1);
    });
    expect(warnSpy).toHaveBeenCalledWith("[rum] failed to load browser RUM SDK", expect.any(Error));
  });
});
