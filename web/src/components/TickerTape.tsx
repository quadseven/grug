import { useState } from "react";

export const TAPE_PAUSED_STORAGE_KEY = "grug_tape_paused";

export interface TickerTapeProps {
  items: readonly string[];
  onDismiss?: () => void;
}

function readInitialPaused(): boolean {
  try {
    const saved = localStorage.getItem(TAPE_PAUSED_STORAGE_KEY);
    if (saved === "1") return true;
    if (saved === "0") return false;
  } catch {
    // Storage may be unavailable in private browsing or restricted contexts.
  }
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

function persistPaused(paused: boolean): void {
  try {
    localStorage.setItem(TAPE_PAUSED_STORAGE_KEY, paused ? "1" : "0");
  } catch {
    // Ignore storage write failures in private browsing modes.
  }
}

export function TickerTape({ items, onDismiss }: TickerTapeProps) {
  const [paused, setPaused] = useState<boolean>(readInitialPaused);

  const toggle = () => {
    setPaused((prev) => {
      const next = !prev;
      persistPaused(next);
      return next;
    });
  };

  return (
    <div className={paused ? "tape paused" : "tape"}>
      <div className="tape-track">
        {items.map((text, index) => (
          <span key={index}>
            {text}
            <span className="dot" aria-hidden="true">
              {" "}
              ●{" "}
            </span>
          </span>
        ))}
      </div>
      <div className="tape-controls">
        <button
          type="button"
          className="tape-toggle"
          aria-pressed={paused}
          aria-label={paused ? "Play scrolling ticker" : "Pause scrolling ticker"}
          onClick={toggle}
        >
          {paused ? (
            <svg width="10" height="10" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true">
              <polygon points="2.5,1.5 10.5,6 2.5,10.5" />
            </svg>
          ) : (
            <svg width="10" height="10" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true">
              <rect x="2" y="1.5" width="3" height="9" />
              <rect x="7" y="1.5" width="3" height="9" />
            </svg>
          )}
          <span aria-hidden="true">{paused ? "Play" : "Pause"}</span>
        </button>
        {onDismiss && (
          <button
            type="button"
            className="tape-x"
            aria-label="Dismiss announcement ticker"
            title="Dismiss"
            onClick={onDismiss}
          >
            ×
          </button>
        )}
      </div>
    </div>
  );
}
