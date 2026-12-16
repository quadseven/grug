import { useEffect } from "react";

/**
 * Sets document.title for the active SPA route or view (WCAG 2.2 SC 2.4.2).
 */
export function useDocumentTitle(title: string): void {
  useEffect(() => {
    document.title = title;
  }, [title]);
}
