import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { FormField } from "./FormField";
import { NavActionButton } from "./NavActionButton";
import { SignOutButton } from "./SignOutButton";
import { SkinRadioGroup, type SkinOption } from "./SkinRadioGroup";
import { ToggleSwitch } from "./ToggleSwitch";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const SAMPLE_SKINS: readonly SkinOption[] = [
  { id: "classic", cap: "Classic", img: "grug-angry.png" },
  { id: "pro", cap: "Professional", img: "grug_professional.png" },
  { id: "mullet", cap: "Mullet", img: "grug_mullet.png" },
];

describe("ToggleSwitch (WCAG 2.1.1 / 4.1.2)", () => {
  it("renders a native button with switch role, aria-checked, aria-label, and title", () => {
    const onChange = vi.fn();
    render(
      <ToggleSwitch
        checked={false}
        onChange={onChange}
        aria-label="Toggle Guard for acme/app"
        title="Toggle Guard"
      />,
    );

    const sw = screen.getByRole("switch", { name: "Toggle Guard for acme/app" });
    expect(sw.tagName).toBe("BUTTON");
    expect(sw.getAttribute("type")).toBe("button");
    expect(sw.getAttribute("aria-checked")).toBe("false");
    expect(sw.getAttribute("title")).toBe("Toggle Guard");
    expect(sw.className).toContain("sw");
    expect(sw.className).not.toContain("on");

    fireEvent.click(sw);
    expect(onChange).toHaveBeenCalledWith(true);
  });

  it("reflects checked state and blocks interaction when disabled", () => {
    const onChange = vi.fn();
    render(
      <ToggleSwitch
        checked={true}
        disabled
        onChange={onChange}
        aria-label="Pause all personas"
      />,
    );

    const sw = screen.getByRole("switch", { name: "Pause all personas" }) as HTMLButtonElement;
    expect(sw.disabled).toBe(true);
    expect(sw.getAttribute("aria-checked")).toBe("true");
    expect(sw.className).toContain("on");

    fireEvent.click(sw);
    expect(onChange).not.toHaveBeenCalled();
  });

  it("supports aria-labelledby and aria-describedby per WCAG 4.1.2 / ARIA16", () => {
    const onChange = vi.fn();
    render(
      <>
        <b id="sw-lbl">Email on block</b>
        <span id="sw-desc">Mail you when a persona blocks a PR.</span>
        <ToggleSwitch
          checked={false}
          onChange={onChange}
          aria-labelledby="sw-lbl"
          aria-describedby="sw-desc"
        />
      </>,
    );

    const sw = screen.getByRole("switch", { name: "Email on block" });
    expect(sw.getAttribute("aria-labelledby")).toBe("sw-lbl");
    expect(sw.getAttribute("aria-describedby")).toBe("sw-desc");
    expect(sw.getAttribute("aria-label")).toBeNull();
  });
});

describe("FormField (WCAG 1.3.1 / 3.3.2 / H44 / ARIA16)", () => {
  it("associates a semantic <label htmlFor> and optional aria-describedby with a native input", () => {
    render(
      <FormField label="Mood sticker" description="Stamped on every Check Run summary.">
        {({ id, descriptionId }) => (
          <input id={id} className="text" aria-describedby={descriptionId} defaultValue="ANGRY" />
        )}
      </FormField>,
    );

    const input = screen.getByLabelText("Mood sticker") as HTMLInputElement;
    expect(input.tagName).toBe("INPUT");
    expect(input.value).toBe("ANGRY");
    const descId = input.getAttribute("aria-describedby");
    expect(descId).toBeTruthy();
    expect(document.getElementById(descId!)?.textContent).toBe("Stamped on every Check Run summary.");
  });

  it("omits descriptionId when description is not provided", () => {
    render(
      <FormField label="Repository name">
        {({ id, descriptionId }) => (
          <input id={id} aria-describedby={descriptionId} />
        )}
      </FormField>,
    );

    const input = screen.getByLabelText("Repository name");
    expect(input.getAttribute("aria-describedby")).toBeNull();
  });

  it("exposes labelId and descriptionId for custom ARIA controls when labeling='labelledby'", () => {
    const onChange = vi.fn();
    render(
      <FormField
        label="Pause all personas"
        description="Stops posting Check Runs everywhere."
        labeling="labelledby"
      >
        {({ labelId, descriptionId }) => (
          <ToggleSwitch
            checked={false}
            onChange={onChange}
            aria-labelledby={labelId}
            aria-describedby={descriptionId}
          />
        )}
      </FormField>,
    );

    const sw = screen.getByRole("switch", { name: "Pause all personas" });
    expect(sw.closest("label")).toBeNull();
    const descId = sw.getAttribute("aria-describedby");
    expect(descId).toBeTruthy();
    expect(document.getElementById(descId!)?.textContent).toBe("Stops posting Check Runs everywhere.");
  });
});

// Compile-time contract checks (verified by `npm run typecheck` and `npm run build`).
// Each @ts-expect-error fails typecheck if the prop constraint is ever loosened.
function _assertAccessibleNameTypeContracts() {
  // @ts-expect-error ToggleSwitch must require either aria-label or aria-labelledby
  const missingName = <ToggleSwitch checked={false} />;
  // @ts-expect-error ToggleSwitch must reject passing both aria-label and aria-labelledby
  const ambiguousName = <ToggleSwitch checked={false} aria-label="A" aria-labelledby="b" />;
  // @ts-expect-error FormField must require label
  const missingLabel = <FormField>{({ id }) => <input id={id} />}</FormField>;
  return [missingName, ambiguousName, missingLabel];
}
void _assertAccessibleNameTypeContracts;

describe("SkinRadioGroup (WCAG 2.1.1 / 4.1.2 roving tabindex)", () => {
  it("exposes radiogroup/radio semantics with roving tabIndex on the selected option", () => {
    render(
      <SkinRadioGroup
        options={SAMPLE_SKINS}
        value="pro"
        onChange={vi.fn()}
        aria-label="Active skin"
      />,
    );

    const group = screen.getByRole("radiogroup", { name: "Active skin" });
    expect(group).toBeTruthy();

    const radios = screen.getAllByRole("radio");
    expect(radios).toHaveLength(3);
    for (const r of radios) {
      expect(r.tagName).toBe("BUTTON");
      expect(r.getAttribute("type")).toBe("button");
    }

    expect(radios[0].getAttribute("aria-checked")).toBe("false");
    expect(radios[0].tabIndex).toBe(-1);
    expect(radios[1].getAttribute("aria-checked")).toBe("true");
    expect(radios[1].tabIndex).toBe(0);
    expect(radios[2].getAttribute("aria-checked")).toBe("false");
    expect(radios[2].tabIndex).toBe(-1);
  });

  it("moves focus and selection with ArrowRight, ArrowLeft, ArrowDown, ArrowUp, Home, and End", () => {
    const onChange = vi.fn();
    render(
      <SkinRadioGroup
        options={SAMPLE_SKINS}
        value="classic"
        onChange={onChange}
      />,
    );

    const radios = screen.getAllByRole("radio");
    radios[0].focus();

    fireEvent.keyDown(radios[0], { key: "ArrowRight" });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ id: "pro" }));
    expect(document.activeElement).toBe(radios[1]);

    fireEvent.keyDown(radios[1], { key: "ArrowDown" });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ id: "mullet" }));
    expect(document.activeElement).toBe(radios[2]);

    // Wraps from last to first on ArrowRight.
    fireEvent.keyDown(radios[2], { key: "ArrowRight" });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ id: "classic" }));
    expect(document.activeElement).toBe(radios[0]);

    // Wraps from first to last on ArrowLeft and ArrowUp.
    fireEvent.keyDown(radios[0], { key: "ArrowLeft" });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ id: "mullet" }));
    expect(document.activeElement).toBe(radios[2]);

    fireEvent.keyDown(radios[2], { key: "ArrowUp" });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ id: "pro" }));
    expect(document.activeElement).toBe(radios[1]);

    fireEvent.keyDown(radios[1], { key: "Home" });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ id: "classic" }));
    expect(document.activeElement).toBe(radios[0]);

    fireEvent.keyDown(radios[0], { key: "End" });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ id: "mullet" }));
    expect(document.activeElement).toBe(radios[2]);
  });

  it("falls back to tabIndex 0 on the first option when value is unrecognized", () => {
    render(
      <SkinRadioGroup
        options={SAMPLE_SKINS}
        value="unknown-skin"
        onChange={vi.fn()}
      />,
    );

    const radios = screen.getAllByRole("radio");
    expect(radios[0].tabIndex).toBe(0);
    expect(radios[1].tabIndex).toBe(-1);
    expect(radios[2].tabIndex).toBe(-1);
  });

  it("allows safe asset basenames and /assets/thumb paths while rejecting external URLs and path traversal", () => {
    const options: readonly SkinOption[] = [
      { id: "bare", cap: "Bare", img: "grug-angry.png" },
      { id: "thumb", cap: "Thumb", img: "/assets/thumb/grug_professional.webp" },
      { id: "protoRel", cap: "ProtoRel", img: "//evil.example/track.png" },
      { id: "external", cap: "External", img: "https://evil.example/track.png" },
      { id: "traversal", cap: "Traversal", img: "../secret.png" },
      { id: "nestedTraversal", cap: "NestedTraversal", img: "/assets/thumb/../../secret.png" },
      { id: "outsideRoot", cap: "OutsideRoot", img: "/api/logout" },
    ];
    const { container } = render(
      <SkinRadioGroup options={options} value="bare" onChange={vi.fn()} />,
    );

    const srcs = Array.from(container.querySelectorAll("img")).map((img) =>
      img.getAttribute("src"),
    );
    expect(srcs).toEqual([
      "/assets/grug-angry.png",
      "/assets/thumb/grug_professional.webp",
      "/assets/thumb/grug-angry.webp",
      "/assets/thumb/grug-angry.webp",
      "/assets/thumb/grug-angry.webp",
      "/assets/thumb/grug-angry.webp",
      "/assets/thumb/grug-angry.webp",
    ]);
  });
});

describe("NavActionButton (WCAG 2.1.1 / 4.1.2)", () => {
  it("renders a native button with aria-current='page' only when active", () => {
    const onClick = vi.fn();
    render(
      <>
        <NavActionButton active onClick={onClick}>Dashboard</NavActionButton>
        <NavActionButton active={false} onClick={onClick}>Activity</NavActionButton>
      </>,
    );

    const dash = screen.getByRole("button", { name: "Dashboard" });
    const actBtn = screen.getByRole("button", { name: "Activity" });

    expect(dash.getAttribute("type")).toBe("button");
    expect(dash.getAttribute("aria-current")).toBe("page");
    expect(dash.className).toContain("active");

    expect(actBtn.getAttribute("type")).toBe("button");
    expect(actBtn.getAttribute("aria-current")).toBeNull();
    expect(actBtn.className).not.toContain("active");

    fireEvent.click(actBtn);
    expect(onClick).toHaveBeenCalledTimes(1);
  });
});

describe("SignOutButton (WCAG 2.1.1 / 4.1.2)", () => {
  it("renders a native button, disables while logging out, posts logout, and navigates home", async () => {
    let resolveLogout!: () => void;
    const fetchMock = vi.fn(
      () => new Promise<Response>((resolve) => {
        resolveLogout = () => resolve(new Response(null, { status: 204 }));
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    render(
      <MemoryRouter initialEntries={["/dashboard"]}>
        <Routes>
          <Route path="/dashboard" element={<SignOutButton />} />
          <Route path="/" element={<div>home</div>} />
        </Routes>
      </MemoryRouter>,
    );

    const btn = screen.getByRole("button", { name: "Sign out" }) as HTMLButtonElement;
    expect(btn.tagName).toBe("BUTTON");
    expect(btn.getAttribute("type")).toBe("button");
    expect(btn.disabled).toBe(false);

    fireEvent.click(btn);
    expect(btn.disabled).toBe(true);
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/api/v1/auth/logout"),
      expect.objectContaining({ method: "POST", credentials: "include" }),
    );

    await act(async () => {
      resolveLogout();
    });

    await waitFor(() => expect(screen.getByText("home")).toBeTruthy());
  });
});
