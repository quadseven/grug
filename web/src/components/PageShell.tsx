import type { ReactNode } from "react";
import { useDocumentTitle } from "../lib/useDocumentTitle";
import { TickerTape } from "./TickerTape";
import "../routes/dashboard-grug.css";

export interface PageShellProps {
  title: string;
  navItems: ReactNode;
  userChip?: ReactNode;
  tapeItems?: readonly string[];
  onTapeDismiss?: () => void;
  footerNote: ReactNode;
  children: ReactNode;
}

export function PageShell({
  title,
  navItems,
  userChip,
  tapeItems,
  onTapeDismiss,
  footerNote,
  children,
}: PageShellProps) {
  useDocumentTitle(title);

  return (
    <div className="grug-dash">
      <a className="skip-link" href="#main-content">
        Skip to main content
      </a>

      {tapeItems && tapeItems.length > 0 && (
        <div role="region" aria-label="Announcements">
          <TickerTape items={tapeItems} onDismiss={onTapeDismiss} />
        </div>
      )}

      <header className="nav">
        <div className="nav-inner">
          <a className="brand" href="/">
            <span className="brand-mark">
              <img src="/assets/thumb/grug-angry.webp" alt="" decoding="async" />
            </span>
            <span>grug</span>
          </a>
          <nav className="links" aria-label="Primary">
            {navItems}
          </nav>
          {userChip}
        </div>
      </header>

      <main id="main-content" className="shell" tabIndex={-1}>
        {children}
      </main>

      <footer>
        <div className="foot-inner">
          <span className="brand serif">grug.</span>
          <span>
            AGPL-3.0. Made in a cave. <a href="/privacy">Privacy</a> ·{" "}
            <a href="/terms">Terms</a>
          </span>
          <span>{footerNote}</span>
        </div>
      </footer>
    </div>
  );
}
