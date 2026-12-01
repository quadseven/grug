import { expect, it } from "vitest";
import lockfile from "../../package-lock.json";

it.each(["react-router", "react-router-dom"] as const)(
  "locks %s to a patched React Router 7 release",
  (name) => {
    const version = lockfile.packages[`node_modules/${name}`].version;
    expect(version).toMatch(/^7\.\d+\.\d+$/);
    expect(version.localeCompare("7.18.5", "en", { numeric: true }), version)
      .toBeGreaterThanOrEqual(0);
  },
);
