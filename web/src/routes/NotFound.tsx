import { PageShell } from "../components/PageShell";
import "./dashboard-grug.css";

export function NotFound() {
  return (
    <PageShell
      title="Page not found - Grug"
      navItems={
        <>
          <a href="/">Home</a>
          <a href="https://github.com/quadseven/grug">Docs</a>
        </>
      }
      footerNote="Grug lose page. Grug shrug."
    >
      <div className="signin-stage">
        <span className="eyebrow"><span className="blob"></span>404 · lost in cave</span>
        <h1>Grug <em>no find</em> page.</h1>
        <p className="signin-sub">// This path not in cave. Maybe bad link. Maybe Grug eat it. Go back to safe ground.</p>
        <a className="btn primary lg signin-cta" href="/">← Back to splash</a>
      </div>
    </PageShell>
  );
}
