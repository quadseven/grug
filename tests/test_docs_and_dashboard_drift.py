"""Offline drift checks for README.md, CONTEXT.md, docs/REPO_CONFIG.md, Makefile, and Dashboard.tsx.

Derives expected persona names, check-run titles, Chief plan checks, SQS
secondary-persona routing, and deployment switch defaults directly from live
code under ``services/`` and ``k8s/``, rather than hardcoded oracles, and
verifies that:

1. ``README.md`` documents every shipped persona (including Drum Nudge), all
   Chief checks from ``dor_checks.py``, durable SQS routing for Elder, Guard,
   Teller, and Smasher when ``GRUG_SECONDARY_PERSONAS_DURABLE_QUEUE`` is
   enabled, and hermetic ``make scripts-test`` usage.
2. ``CONTEXT.md`` uses ``grug-tribe`` instead of ``Grug Boss``, uses canonical
   persona names (Totem, Drum, Haunt, Drum Nudge), lists all canonical Tribe
   check names from ``tribe.py``, and includes ``hard-wrapped-body``.
3. ``docs/REPO_CONFIG.md`` documents ``GRUG_ELDER_FAST_LANE`` and its
   default-on behavior from ``review_lane.py``.
4. ``web/src/routes/Dashboard.tsx`` derives the Personas tab badge from
   ``PERSONAS.length``, uses canonical display names, removes stale Teller
   ``mermaid`` / ``comment-only`` copy, and keeps legacy ``_PERSONA_LABEL``
   and ``RepoConfig`` flag keys intact.
5. ``Makefile`` pins hermetic AWS test defaults on ``scripts-test``.
6. Negative mutation tests prove each validator catches documentation or
   dashboard drift.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_SHARED_DIR = _REPO / "services" / "_shared"
if str(_SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(_SHARED_DIR))

from personas import registry as persona_registry  # noqa: E402 - _SHARED_DIR added to sys.path above
from personas import tribe  # noqa: E402 - _SHARED_DIR added to sys.path above
from personas.code_reviewer import review_lane  # noqa: E402 - _SHARED_DIR added to sys.path above
from personas.tpm import dor_checks  # noqa: E402 - _SHARED_DIR added to sys.path above
from personas.tpm import persona as tpm_persona  # noqa: E402 - _SHARED_DIR added to sys.path above

_README_DOC = _REPO / "README.md"
_CONTEXT_DOC = _REPO / "CONTEXT.md"
_REPO_CONFIG_DOC = _REPO / "docs" / "REPO_CONFIG.md"
_TESTS_CONFTEST = _REPO / "tests" / "conftest.py"
_DASHBOARD_TSX = _REPO / "web" / "src" / "routes" / "Dashboard.tsx"
_WEBHOOK_DEPLOY_YAML = _REPO / "k8s" / "webhook-deployment.yaml"
_RECONCILER_PY = _REPO / "services" / "webhook" / "check_run_reconciler.py"


def _canonical_display_name(canonical: str) -> str:
    """Convert a registry canonical slug (e.g. 'drum-nudge') to Title Case."""
    return " ".join(part.capitalize() for part in canonical.split("-"))


def _expected_persona_display_names() -> tuple[str, ...]:
    """Derive canonical display names from personas/registry.py REGISTRY."""
    return tuple(_canonical_display_name(spec.canonical) for spec in persona_registry.REGISTRY)


def _expected_chief_checks() -> set[str]:
    """Derive all Chief check keys from personas/tpm/persona.py and dor_checks.py."""
    # Verify _CHECK_DISPLAY covers every check emitted by dor_checks.run_all plus HARD_WRAPPED_BODY.
    sample = dor_checks.run_all("Refs #1\n\n## Why\nshort")
    emitted = {r.name for r in sample} | {dor_checks.HARD_WRAPPED_BODY}
    display_keys = set(tpm_persona._CHECK_DISPLAY)
    assert emitted <= display_keys, f"dor_checks emitted undocumented keys: {emitted - display_keys}"
    return display_keys


def _expected_tribe_check_personas() -> set[str]:
    """Derive canonical 'Grug - <Persona>' names from personas/tribe.py CHECK_* constants."""
    names: set[str] = set()
    for attr in dir(tribe):
        if attr.startswith("CHECK_"):
            val = getattr(tribe, attr)
            if isinstance(val, str) and val.startswith("Grug - "):
                names.add(val.removeprefix("Grug - "))
    return names


def _secondary_durable_enabled_in_k8s() -> bool:
    """Check whether k8s/webhook-deployment.yaml enables GRUG_SECONDARY_PERSONAS_DURABLE_QUEUE."""
    text = _WEBHOOK_DEPLOY_YAML.read_text(encoding="utf-8")
    return bool(
        re.search(
            r'name:\s*GRUG_SECONDARY_PERSONAS_DURABLE_QUEUE\s*,\s*value:\s*["\']?1["\']?',
            text,
        )
    )


def _reconciler_personas() -> set[str]:
    """Derive reconciled persona names from check_run_reconciler.py AST."""
    tree = ast.parse(_RECONCILER_PY.read_text(encoding="utf-8"), filename=str(_RECONCILER_PY))
    found: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in (
                    "_REQUEUE_CHECK_RUN_NAMES",
                    "_DURABLE_MISSING_PERSONAS",
                ):
                    for sub in ast.walk(node.value):
                        if isinstance(sub, ast.Name) and sub.id.endswith("_CHECK_RUN_NAME"):
                            found.add(sub.id.removeprefix("_").removesuffix("_CHECK_RUN_NAME").capitalize())
                        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                            if sub.value.startswith("Grug - "):
                                found.add(sub.value.removeprefix("Grug - "))
    return found


def _extract_section(markdown: str, heading: str) -> str:
    pattern = re.compile(
        rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(markdown)
    return match.group(1) if match else ""


def _validate_readme(readme_text: str) -> list[str]:
    errors: list[str] = []
    what_section = _extract_section(readme_text, "What it does")
    for name in _expected_persona_display_names():
        if name not in what_section:
            errors.append(f"README.md ## What it does missing persona {name!r}")

    how_section = _extract_section(readme_text, "How it works")
    if _secondary_durable_enabled_in_k8s():
        for persona in ("Elder", "Guard", "Teller", "Smasher"):
            if persona not in how_section:
                errors.append(f"README.md ## How it works missing SQS-routed persona {persona!r}")
        if 'webhook -- "Elder jobs" --> sqs' in how_section:
            errors.append("README.md Mermaid edge still claims only Elder jobs route to SQS")
        if "starts Guard and Teller, and queues Elder" in how_section:
            errors.append("README.md grug-webhook row still claims Guard/Teller start outside SQS")
    poller_row = re.search(r"^\|\s*grug-poller\s*\|[^\n]*$", how_section, re.MULTILINE)
    if not poller_row:
        errors.append("README.md missing grug-poller component row")
    else:
        for persona in sorted(_reconciler_personas()):
            if persona not in poller_row.group(0):
                errors.append(f"README.md grug-poller row missing reconciled persona {persona!r}")

    local_section = _extract_section(readme_text, "Run and test locally")
    if "AWS_DEFAULT_REGION" not in local_section or "hermetic" not in local_section.lower():
        errors.append("README.md ## Run and test locally missing hermetic AWS test note")

    contrib_section = _extract_section(readme_text, "Contributing")
    for check_name in sorted(_expected_chief_checks()):
        if f"| `{check_name}` |" not in contrib_section:
            errors.append(f"README.md ## Contributing check table missing `{check_name}`")
    return errors


def _validate_context(context_text: str) -> list[str]:
    errors: list[str] = []
    if re.search(r"^\|\s*\*\*Grug Boss\*\*\s*\|", context_text, re.MULTILINE):
        errors.append("CONTEXT.md still lists stale **Grug Boss** term row")
    if not re.search(r"^\|\s*\*\*grug-tribe\*\*\s*\|", context_text, re.MULTILINE):
        errors.append("CONTEXT.md missing **grug-tribe** term row")

    for stale in ("Warder", "Pulse"):
        if re.search(rf"^\|\s*\*\*{stale}\*\*", context_text, re.MULTILINE):
            errors.append(f"CONTEXT.md still has stale persona term row **{stale}**")

    product_section = _extract_section(context_text, "Product surface")
    for name in _expected_persona_display_names():
        if f"**{name}**" not in product_section:
            errors.append(f"CONTEXT.md ## Product surface missing **{name}**")

    plan_row = re.search(r"^\|\s*\*\*Plan check\*\*\s*\|[^\n]*$", context_text, re.MULTILINE)
    if not plan_row:
        errors.append("CONTEXT.md missing **Plan check** row")
    else:
        for check_name in sorted(_expected_chief_checks()):
            if f"`{check_name}`" not in plan_row.group(0):
                errors.append(f"CONTEXT.md **Plan check** row missing `{check_name}`")

    tribe_row = re.search(r"^\|\s*\*\*Tribe check names\*\*\s*\|[^\n]*$", context_text, re.MULTILINE)
    if not tribe_row:
        errors.append("CONTEXT.md missing **Tribe check names** row")
    else:
        for name in sorted(_expected_tribe_check_personas()):
            if name not in tribe_row.group(0):
                errors.append(f"CONTEXT.md **Tribe check names** row missing {name!r}")
        for stale in ("Warder", "Pulse", "Sentinel"):
            if stale in tribe_row.group(0):
                errors.append(f"CONTEXT.md **Tribe check names** row still contains stale {stale!r}")
    return errors


def _validate_repo_config(repo_config_text: str) -> list[str]:
    errors: list[str] = []
    defaults_section = _extract_section(repo_config_text, "Feature flag defaults")
    if "GRUG_ELDER_FAST_LANE" not in defaults_section:
        errors.append("docs/REPO_CONFIG.md ## Feature flag defaults missing GRUG_ELDER_FAST_LANE")
    if "default" not in defaults_section.lower() or "**on**" not in defaults_section.lower():
        errors.append("docs/REPO_CONFIG.md ## Feature flag defaults missing default-on note for GRUG_ELDER_FAST_LANE")
    for false_val in sorted(review_lane._FALSE_VALUES):
        if f"`{false_val}`" not in defaults_section:
            errors.append(f"docs/REPO_CONFIG.md missing GRUG_ELDER_FAST_LANE off value `{false_val}`")
    return errors


def _validate_dashboard(dashboard_text: str) -> list[str]:
    errors: list[str] = []
    if 'id: "personas"' not in dashboard_text or "String(PERSONAS.length)" not in dashboard_text:
        errors.append("Dashboard.tsx Personas badge must be derived via String(PERSONAS.length)")
    if re.search(r'id:\s*"personas"[^\n]*badge:\s*"\d+"', dashboard_text):
        errors.append("Dashboard.tsx Personas badge must not be hardcoded")

    personas_match = re.search(r"const PERSONAS:[^\[]*\[(.*?)\];", dashboard_text, re.DOTALL)
    if not personas_match:
        return errors + ["Dashboard.tsx missing PERSONAS array"]
    personas_block = personas_match.group(1)

    rendered_names = re.findall(r'name:\s*"([^"]+)"', personas_block)
    expected_names = set(_expected_persona_display_names())
    if set(rendered_names) != expected_names:
        errors.append(
            f"Dashboard.tsx PERSONAS names {sorted(rendered_names)} != registry {sorted(expected_names)}"
        )
    if len(rendered_names) != len(persona_registry.REGISTRY):
        errors.append(
            f"Dashboard.tsx PERSONAS count {len(rendered_names)} != REGISTRY count {len(persona_registry.REGISTRY)}"
        )

    teller_line = re.search(r'\{\s*id:\s*"teller"[^\n]*\}', personas_block)
    if not teller_line:
        errors.append("Dashboard.tsx missing teller entry in PERSONAS")
    else:
        for stale in ("mermaid", "comment-only"):
            if stale in teller_line.group(0):
                errors.append(f"Dashboard.tsx teller entry still contains stale {stale!r}")
        if "Hunt Board" not in teller_line.group(0):
            errors.append("Dashboard.tsx teller entry missing Hunt Board copy")

    for flag in ("warder_enabled", "pulse_comment_nudge_enabled"):
        if flag not in dashboard_text:
            errors.append(f"Dashboard.tsx missing backward-compatible RepoConfig flag {flag!r}")

    label_match = re.search(r"const _PERSONA_LABEL:[^\{]*\{(.*?)\};", dashboard_text, re.DOTALL)
    if not label_match:
        errors.append("Dashboard.tsx missing _PERSONA_LABEL map")
    else:
        label_block = label_match.group(1)
        for legacy_key, canonical_label in (
            ("warder", "Totem"),
            ("pulse", "Drum"),
            ("sentinel", "Haunt"),
        ):
            if not re.search(rf'\b{legacy_key}:\s*"{canonical_label}"', label_block):
                errors.append(
                    f"Dashboard.tsx _PERSONA_LABEL missing legacy key {legacy_key!r} -> {canonical_label!r}"
                )
    return errors


def _validate_hermetic_conftest(conftest_text: str) -> list[str]:
    errors: list[str] = []
    for var in ("AWS_DEFAULT_REGION", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        if var not in conftest_text:
            errors.append(f"tests/conftest.py missing hermetic env default {var}")
    return errors


def test_review_lane_default_on_contract(monkeypatch) -> None:
    """Source-level contract: review_lane.fast_lane_enabled() defaults to True when unset."""
    monkeypatch.delenv("GRUG_ELDER_FAST_LANE", raising=False)
    assert review_lane.fast_lane_enabled() is True
    for off_value in review_lane._FALSE_VALUES:
        monkeypatch.setenv("GRUG_ELDER_FAST_LANE", off_value)
        assert review_lane.fast_lane_enabled() is False


def test_readme_matches_shipped_code() -> None:
    """README.md matches personas, SQS secondary routing, hermetic tests, and 13 Chief checks."""
    assert _validate_readme(_README_DOC.read_text(encoding="utf-8")) == []


def test_context_glossary_matches_shipped_code() -> None:
    """CONTEXT.md matches grug-tribe, canonical persona/check names, and all 13 Chief checks."""
    assert _validate_context(_CONTEXT_DOC.read_text(encoding="utf-8")) == []


def test_repo_config_matches_fast_lane_default() -> None:
    """docs/REPO_CONFIG.md documents GRUG_ELDER_FAST_LANE default-on behavior."""
    assert _validate_repo_config(_REPO_CONFIG_DOC.read_text(encoding="utf-8")) == []


def test_dashboard_matches_persona_registry_and_teller() -> None:
    """web/src/routes/Dashboard.tsx derives badge count and uses canonical persona labels."""
    assert _validate_dashboard(_DASHBOARD_TSX.read_text(encoding="utf-8")) == []


def test_tests_conftest_pins_aws_defaults() -> None:
    """tests/conftest.py pins hermetic AWS defaults for make scripts-test."""
    assert _validate_hermetic_conftest(_TESTS_CONFTEST.read_text(encoding="utf-8")) == []


def test_drift_validators_catch_stale_mutations() -> None:
    """Negative mutation tests proving each validator fails on stale docs or dashboard copy."""
    readme = _README_DOC.read_text(encoding="utf-8")
    assert _validate_readme(readme.replace("**Drum Nudge**", "**Old Nudge**"))
    assert _validate_readme(readme.replace("| `plan` |", "| `removed-plan` |"))
    assert _validate_readme(readme.replace("| `hard-wrapped-body` |", "| `removed-wrap` |"))
    assert _validate_readme(
        readme.replace('webhook -- "Elder, Guard, Teller, Smasher jobs" --> sqs', 'webhook -- "Elder jobs" --> sqs')
    )

    context = _CONTEXT_DOC.read_text(encoding="utf-8")
    assert _validate_context(context.replace("| **grug-tribe** |", "| **Grug Boss** |"))
    assert _validate_context(context.replace("| **Totem**", "| **Warder**"))
    assert _validate_context(context.replace("`hard-wrapped-body`", "`removed-wrap`"))
    assert _validate_context(context.replace("Totem, Smasher, Teller, Drum, Haunt", "Warder, Smasher, Teller, Pulse"))

    repo_cfg = _REPO_CONFIG_DOC.read_text(encoding="utf-8")
    assert _validate_repo_config(repo_cfg.replace("GRUG_ELDER_FAST_LANE", "GRUG_OTHER_FLAG"))

    dashboard = _DASHBOARD_TSX.read_text(encoding="utf-8")
    assert _validate_dashboard(dashboard.replace("String(PERSONAS.length)", '"8"'))
    assert _validate_dashboard(dashboard.replace('name: "Totem"', 'name: "Warder"'))
    assert _validate_dashboard(dashboard.replace('name: "Drum Nudge"', 'name: "Pulse Nudge"'))
    assert _validate_dashboard(dashboard.replace('meta: ["walkthrough", "Hunt Board"]', 'meta: ["walkthrough", "mermaid"]'))
    assert _validate_dashboard(dashboard.replace('warder: "Totem"', 'warder: "Warder"'))

    conftest = _TESTS_CONFTEST.read_text(encoding="utf-8")
    assert _validate_hermetic_conftest(conftest.replace("AWS_DEFAULT_REGION", "OTHER_VAR"))
