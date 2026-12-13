import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { API_BASE } from "../lib/api";

export function SignOutButton() {
  const nav = useNavigate();
  const [busy, setBusy] = useState(false);

  return (
    <button
      type="button"
      className="btn sm ghost"
      disabled={busy}
      onClick={async () => {
        setBusy(true);
        try {
          await fetch(`${API_BASE}/api/v1/auth/logout`, {
            method: "POST",
            credentials: "include",
          });
        } catch {
          /* ignore */
        }
        nav("/", { replace: true });
      }}
    >
      Sign out
    </button>
  );
}
