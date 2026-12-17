"""Unit tests for the pure `.grug.yaml` parser (personas/code_reviewer/repo_config)."""
from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from personas.code_reviewer import quarantine
from personas.code_reviewer import repo_config as rc


def test_missing_or_blank_file_changes_nothing():
    for text in (None, "", "   \n# only a comment\n"):
        cfg = rc.parse_repo_config(text)
        assert cfg == rc.RepoConfig()
        assert cfg.problems == ()
        assert rc.config_note(cfg) == ""


def test_all_three_keys_parse():
    cfg = rc.parse_repo_config(
        "ignore:\n  - vendor/**\n  - '*.lock'\n"
        "path_instructions:\n"
        "  - path: 'k8s/**'\n    instructions: check resource limits\n"
        "min_inline_severity: medium\n"
    )
    assert cfg.ignore == ("vendor/**", "*.lock")
    assert cfg.path_instructions == (
        rc.PathInstruction("k8s/**", "check resource limits"),
    )
    assert cfg.min_inline_severity == "medium"
    assert cfg.problems == ()


def test_invalid_yaml_is_one_note_and_otherwise_no_change():
    cfg = rc.parse_repo_config("ignore: [unclosed\n  : :\n")
    assert cfg.ignore == () and cfg.path_instructions == ()
    assert cfg.min_inline_severity is None
    assert len(cfg.problems) == 1
    note = rc.config_note(cfg)
    assert note.count(".grug.yaml") >= 1
    assert note.count("\n\n") == 1  # a single paragraph


def test_non_mapping_top_level_is_malformed():
    cfg = rc.parse_repo_config("- just\n- a list\n")
    assert len(cfg.problems) == 1


def test_unknown_keys_are_noted_once_and_known_keys_still_apply():
    cfg = rc.parse_repo_config("ignore: ['a/**']\nfoo: 1\nbar: 2\n")
    assert cfg.ignore == ("a/**",)
    assert len(cfg.problems) == 1
    assert "foo" in cfg.problems[0] and "bar" in cfg.problems[0]
    assert rc.config_note(cfg).count("\n\n") == 1


def test_bad_severity_is_ignored_with_a_note():
    cfg = rc.parse_repo_config("min_inline_severity: urgent\n")
    assert cfg.min_inline_severity is None


def test_corpus_key_parses():
    cfg = rc.parse_repo_config("corpus:\n  - 'tests/**/data/*'\n  - 'corpus/defects/**'\n")
    assert cfg.corpus == ("tests/**/data/*", "corpus/defects/**")
    assert cfg.problems == ()


def test_corpus_non_list_is_a_problem_and_drops():
    cfg = rc.parse_repo_config("corpus: just-a-string\n")
    assert cfg.corpus == ()
    assert len(cfg.problems) == 1
    assert "corpus" in cfg.problems[0]


def test_is_corpus_path_matches_glob():
    cfg = rc.parse_repo_config("corpus:\n  - 'tests/**/data/*'\n")
    assert rc.is_corpus_path("tests/fixtures/data/defect.json", cfg)
    assert rc.is_corpus_path("tests/sub/data/x.yaml", cfg)
    assert not rc.is_corpus_path("tests/fixtures/data/defect.json", rc.RepoConfig())


def test_split_ignored_hunks_returns_corpus_paths():
    class Hunk:
        def __init__(self, path): self.file_path = path

    hunks = (Hunk("src/a.py"), Hunk("tests/data/defect.json"), Hunk("src/b.py"))
    cfg = rc.parse_repo_config(
        "ignore:\n  - 'src/**'\n"
        "corpus:\n  - 'tests/data/**'\n"
    )
    kept, ignored, corpus = rc.split_ignored_hunks(hunks, cfg)
    assert tuple(h.file_path for h in kept) == ("tests/data/defect.json",)
    assert ignored == ("src/a.py", "src/b.py")
    assert corpus == ("tests/data/defect.json",)


def test_split_ignored_hunks_ignore_wins_over_corpus():
    class Hunk:
        def __init__(self, path): self.file_path = path

    hunks = (Hunk("src/a.py"),)
    cfg = rc.parse_repo_config(
        "ignore:\n  - 'src/**'\n"
        "corpus:\n  - 'src/**'\n"
    )
    kept, ignored, corpus = rc.split_ignored_hunks(hunks, cfg)
    assert kept == ()
    assert ignored == ("src/a.py",)
    assert corpus == ()


def test_config_note_names_corpus_paths():
    cfg = rc.parse_repo_config(
        "ignore:\n  - 'vendor/**'\n"
        "corpus:\n  - 'tests/data/**'\n"
    )
    note = rc.config_note(cfg, ignored_paths=("vendor/x.py",), corpus_paths=("tests/data/d.json",))
    assert "skipped by .grug.yaml `ignore`" in note
    assert "treated by .grug.yaml `corpus` as reviewed defect data" in note
    assert "tests/data/d.json" in note


def test_config_note_corpus_only():
    cfg = rc.parse_repo_config("corpus:\n  - 'tests/data/**'\n")
    note = rc.config_note(cfg, corpus_paths=("tests/data/d.json",))
    assert note.count("\n\n") == 1
    assert "tests/data/d.json" in note


def test_no_corpus_means_empty_tuple():
    cfg = rc.parse_repo_config("ignore:\n  - 'vendor/**'\n")
    assert cfg.corpus == ()
    assert len(cfg.problems) == 1


def test_bad_path_instruction_entries_are_skipped_good_ones_kept():
    cfg = rc.parse_repo_config(
        "path_instructions:\n"
        "  - path: 'a/**'\n    instructions: ok\n"
        "  - path: 'b/**'\n"
        "  - just a string\n"
    )
    assert cfg.path_instructions == (rc.PathInstruction("a/**", "ok"),)
    assert len(cfg.problems) == 1


def test_ignore_must_be_a_list_of_strings():
    cfg = rc.parse_repo_config("ignore: 'vendor/**'\n")
    assert cfg.ignore == ()
    assert len(cfg.problems) == 1


def test_glob_semantics():
    cfg = rc.RepoConfig(ignore=("vendor/**", "*.lock", "docs/*.md", "gen/**/out.py"))
    assert rc.is_ignored("vendor/a/b.go", cfg)
    assert rc.is_ignored("poetry.lock", cfg)
    assert rc.is_ignored("sub/dir/uv.lock", cfg)  # slash-free pattern: any depth
    assert rc.is_ignored("docs/a.md", cfg)
    assert not rc.is_ignored("docs/deep/a.md", cfg)  # * stays in one segment
    assert rc.is_ignored("gen/out.py", cfg)  # ** matches zero dirs
    assert rc.is_ignored("gen/x/y/out.py", cfg)
    assert not rc.is_ignored("src/vendor/a.go", cfg)
    assert not rc.is_ignored("src/x.py", rc.RepoConfig())


def test_instructions_block_only_for_matching_paths():
    cfg = rc.RepoConfig(path_instructions=(
        rc.PathInstruction("k8s/**", "check resource limits"),
        rc.PathInstruction("docs/**", "check links"),
    ))
    block = rc.instructions_block(["k8s/app.yaml", "src/x.py"], cfg)
    assert block is not None
    assert "check resource limits" in block and "k8s/app.yaml" in block
    assert "check links" not in block
    assert rc.instructions_block(["src/x.py"], cfg) is None


def test_inline_floor():
    cfg = rc.RepoConfig(min_inline_severity="high")
    assert not rc.meets_inline_floor("low", cfg)
    assert not rc.meets_inline_floor("medium", cfg)
    assert rc.meets_inline_floor("high", cfg)
    assert rc.meets_inline_floor("critical", cfg)
    assert rc.meets_inline_floor("low", rc.RepoConfig())


# --- skip_prs (grug#1439) ---------------------------------------------------

SkipPrs, skip_pr_rule, parse_repo_config = rc.SkipPrs, rc.skip_pr_rule, rc.parse_repo_config


def test_skip_prs_parses_all_three_lists():
    cfg = parse_repo_config(
        "skip_prs:\n  authors: [a]\n  labels: [l]\n  title_patterns: ['t*']\n"
    )
    assert cfg.skip_prs == SkipPrs(("a",), ("l",), ("t*",))
    assert cfg.problems == ()


def test_skip_prs_bad_shapes_are_problems_not_raises():
    assert parse_repo_config("skip_prs: [a]\n").problems
    cfg = parse_repo_config("skip_prs:\n  authors: a\n  bogus: [x]\n")
    assert cfg.skip_prs == SkipPrs()
    assert len(cfg.problems) == 2


def test_skip_pr_rule_matches_and_misses():
    cfg = parse_repo_config(
        "skip_prs:\n  authors: ['Bot[bot]']\n  labels: [generated]\n"
        "  title_patterns: ['chore(deps)*']\n"
    )
    assert skip_pr_rule(cfg, author="bot[bot]", labels=(), title="x") == "author `Bot[bot]`"
    assert skip_pr_rule(cfg, author="h", labels=("GENERATED",), title="x") == "label `generated`"
    assert skip_pr_rule(cfg, author="h", labels=(), title="Chore(deps): bump") == (
        "title pattern `chore(deps)*`"
    )
    assert skip_pr_rule(cfg, author="h", labels=("other",), title="feat: x") is None
    assert skip_pr_rule(parse_repo_config(None), author="bot[bot]", labels=(), title="x") is None


# --- elder_mute_* (#1436) ---------------------------------------------------

def test_mute_settings_default_and_parse():
    cfg = rc.parse_repo_config(None)
    assert (cfg.elder_mute_min_labeled, cfg.elder_mute_below_precision) == (20, 0.2)
    assert cfg.elder_mute_locked_classes == ()
    cfg = rc.parse_repo_config(
        "elder_mute_min_labeled: 30\nelder_mute_below_precision: 0.1\n"
        "elder_mute_locked_classes: [a, b]\n"
    )
    assert cfg.elder_mute_min_labeled == 30
    assert cfg.elder_mute_below_precision == 0.1
    assert cfg.elder_mute_locked_classes == ("a", "b")
    assert cfg.problems == ()


def test_bad_mute_settings_keep_defaults_and_report():
    cfg = rc.parse_repo_config(
        "elder_mute_min_labeled: lots\nelder_mute_below_precision: 2\n"
        "elder_mute_locked_classes: nope\n"
    )
    assert (cfg.elder_mute_min_labeled, cfg.elder_mute_below_precision) == (20, 0.2)
    assert cfg.elder_mute_locked_classes == ()
    assert len(cfg.problems) == 3


# --- doc-drift regression checks --------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]+)`")


def _markdown_section(markdown: str, heading: str) -> str:
    """Return the body of a level-2 markdown section (`## <heading>`)."""
    pattern = re.compile(
        rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(markdown)
    assert match is not None, f"missing section `## {heading}`"
    return match.group(1)


def _missing_documented_tokens(markdown: str, expected: Iterable[str]) -> set[str]:
    """Return any expected tokens not documented in backticks within `markdown`."""
    documented = frozenset(_BACKTICK_TOKEN_RE.findall(markdown))
    return set(expected) - documented


def test_readme_documents_all_known_keys():
    """Contract: README.md Configuration section documents every key in repo_config._KNOWN_KEYS."""
    readme = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
    section = _markdown_section(readme, "Configuration")
    missing = _missing_documented_tokens(section, rc._KNOWN_KEYS)
    assert missing == set(), f"README.md omits _KNOWN_KEYS: {sorted(missing)}"


def test_repo_config_doc_documents_all_known_keys():
    """Contract: docs/REPO_CONFIG.md Keys section documents every key in repo_config._KNOWN_KEYS."""
    doc = (_REPO_ROOT / "docs/REPO_CONFIG.md").read_text(encoding="utf-8")
    section = _markdown_section(doc, "Keys")
    missing = _missing_documented_tokens(section, rc._KNOWN_KEYS)
    assert missing == set(), f"docs/REPO_CONFIG.md omits _KNOWN_KEYS: {sorted(missing)}"


def test_repo_config_doc_documents_all_quarantine_config_globs():
    """Contract: docs/REPO_CONFIG.md Code-only security pass documents every glob in quarantine._CONFIG_GLOBS."""
    doc = (_REPO_ROOT / "docs/REPO_CONFIG.md").read_text(encoding="utf-8")
    section = _markdown_section(doc, "Code-only security pass")
    missing = _missing_documented_tokens(section, quarantine._CONFIG_GLOBS)
    assert missing == set(), f"docs/REPO_CONFIG.md omits _CONFIG_GLOBS: {sorted(missing)}"


def test_drift_check_fails_when_known_key_is_removed():
    """Negative test: removing a _KNOWN_KEYS token from parsed doc content reports it as missing."""
    sample_key = sorted(rc._KNOWN_KEYS)[0]
    for rel_path, heading in (("README.md", "Configuration"), ("docs/REPO_CONFIG.md", "Keys")):
        section = _markdown_section((_REPO_ROOT / rel_path).read_text(encoding="utf-8"), heading)
        mutated = section.replace(f"`{sample_key}`", "")
        assert _missing_documented_tokens(mutated, rc._KNOWN_KEYS) == {sample_key}


def test_drift_check_fails_when_config_glob_is_removed():
    """Negative test: removing a _CONFIG_GLOBS token from parsed doc content reports it as missing."""
    sample_glob = quarantine._CONFIG_GLOBS[0]
    section = _markdown_section(
        (_REPO_ROOT / "docs/REPO_CONFIG.md").read_text(encoding="utf-8"),
        "Code-only security pass",
    )
    mutated = section.replace(f"`{sample_glob}`", "")
    assert _missing_documented_tokens(mutated, quarantine._CONFIG_GLOBS) == {sample_glob}
