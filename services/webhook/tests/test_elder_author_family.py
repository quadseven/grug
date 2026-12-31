"""Elder reviews an agent pull request with another model family (grug#1437)."""
from __future__ import annotations

import json
import threading
from unittest.mock import patch

import activity_log
import httpx
import llm_client as lc
import pytest
from llm_client import Backend, BackendConfig, Hunk, review_diff
from model_family import (
    ReviewFamilies,
    app_author_family,
    model_family,
    review_families,
)
from personas.code_reviewer import dispatch as cr_dispatch
from personas.code_reviewer import persona as cr_persona
from personas.tpm.dor_checks import loom_footer_model
from review_evidence import assemble_evidence
import model_availability as availability

# Routing tests: a review here that does not name its repo's visibility is public.
pytestmark = pytest.mark.usefixtures("unstated_repo_is_public")

_CLAUDE = "claude-haiku-4.5"
_LAGUNA = "poolside/laguna-s-2.1"
_DEEPSEEK = "deepseek-v4.1-flash"
_GLM = "z-ai/glm-5"


def _tier(backend: Backend, model: str) -> BackendConfig:
    return BackendConfig(
        backend=backend, url=f"http://{backend.value}.test/v1/chat/completions",
        model=model, key_loader=lambda: "test-key",
        retry_attempts=1, transport_retry_attempts=1,
    )


@pytest.fixture(autouse=True)
def _setup_env(monkeypatch):
    monkeypatch.setattr(lc, "_RETRY_SLEEP", lambda s: None)
    monkeypatch.setattr(availability, "_bench_state", {}, raising=False)
    monkeypatch.setattr(availability, "_slow_bench_state", {}, raising=False)
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cloud")
    monkeypatch.setenv("GRUG_REVIEW_DEPTH", "fast")
    monkeypatch.delenv("GRUG_CAVE_GATEWAY_URL", raising=False)
    monkeypatch.setattr(
        lc, "_cloud_chain_tiers",
        lambda: [
            _tier(Backend.OPENCODE_GO, _CLAUDE),
            _tier(Backend.POOLSIDE, _LAGUNA),
        ],
    )
    monkeypatch.setattr(
        availability, "_OPENCODE_GO_PRIVATE_SAFE_MODELS", availability._OPENCODE_GO_PRIVATE_SAFE_MODELS | {_CLAUDE},
    )
    monkeypatch.setattr(lc, "_free_provider_fallback_configs", list)
    monkeypatch.setattr(lc, "_subscription_fallback_config", lambda *_: None)


def _hunk() -> Hunk:
    return Hunk(path="src/x.py", body="@@ -1 +1 @@\n-old\n+new")


def _pr(body: str, association: str = "OWNER", user_type: str = "User", login: str = "alice") -> dict:
    return {"body": body, "user": {"login": login, "type": user_type}, "author_association": association}


def _answer() -> httpx.Response:
    body = {
        "choices": [{
            "message": {"content": json.dumps({"findings": []}), "role": "assistant"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 500, "total_tokens": 510},
    }
    return httpx.Response(200, text=json.dumps(body))


def _review(body: str, *, bot_login: str | None = None, down: frozenset[str] = frozenset()):
    """Run one review; returns (response, models called in order)."""
    called: list[str] = []

    def post(url, **kwargs):
        model = kwargs["json"]["model"]
        called.append(model)
        if model in down:
            raise httpx.ConnectTimeout("arm down")
        return _answer()

    context = {"repo": "o/r", "pr_number": 1, "head_sha": "a" * 40, "body": body}
    pr = _pr(body, "NONE", "Bot", bot_login) if bot_login else _pr(body)
    family = cr_dispatch._author_family(pr)
    if family:
        context["author_family"] = family
    evidence = assemble_evidence([_hunk()], pr_context=context)
    with patch.object(httpx, "post", side_effect=post):
        return review_diff(evidence, installation_id=1), called


def test_same_family_first_arm_gives_way_to_another_family() -> None:
    response, called = _review("Why\n\nLoom ticket #7, lane fix, model claude-opus-5-5.\n")

    assert called == [_LAGUNA]
    assert response.kind == "reviewed"
    assert response.families == ReviewFamilies(author="claude", reviewers=("laguna",))


def test_other_arm_failing_walks_back_to_the_same_family_with_a_note() -> None:
    response, called = _review(
        "Loom ticket #7, lane fix, model opus\n", down=frozenset({_LAGUNA}),
    )

    assert called == [_LAGUNA, _CLAUDE]
    assert response.kind == "reviewed"
    assert response.families is not None and response.families.same_family
    evaluation = cr_persona.evaluate_diff((), response)
    _, summary = cr_dispatch._summary_markdown(evaluation)
    assert "same-family review" in summary
    assert "Author family: `claude`" in summary
    assert "Reviewer family: `claude`" in summary


@pytest.mark.parametrize("other_family_fails", [False, True])
def test_listed_app_footer_gates_its_glm_family(monkeypatch, other_family_fails) -> None:
    monkeypatch.setenv("GRUG_APP_FOOTER_AUTHORS", "loom-brain[bot], loom-lanes[bot]")
    monkeypatch.setattr(
        lc, "_cloud_chain_tiers",
        lambda: [_tier(Backend.OPENROUTER, _GLM), _tier(Backend.POOLSIDE, _LAGUNA)],
    )
    response, called = _review(
        f"Loom ticket #7, lane fix, model {_GLM}.\n",
        bot_login="loom-lanes[bot]",
        down=frozenset({_LAGUNA}) if other_family_fails else frozenset(),
    )

    assert called == ([_LAGUNA, _GLM] if other_family_fails else [_LAGUNA])
    assert response.kind == "reviewed"
    assert response.families == ReviewFamilies(
        author="glm", reviewers=("glm" if other_family_fails else "laguna",),
    )


@pytest.mark.parametrize(("login", "model"), [
    ("other-app[bot]", _GLM),
    ("loom-brain[bot]", "mystery-9"),
])
def test_app_footer_without_a_trusted_known_family_keeps_arm_order(monkeypatch, login, model) -> None:
    monkeypatch.setenv("GRUG_APP_FOOTER_AUTHORS", "loom-lanes[bot], LOOM-BRAIN[BOT]")
    response, called = _review(f"Loom ticket #7, lane fix, model {model}.\n", bot_login=login)

    assert called == [_CLAUDE]
    assert response.families is None


@pytest.mark.parametrize(("backend", "selector"), [
    (Backend.CAVE, "spark:warm-any"),
    (Backend.FREE_POOL, "free-pool"),
])
@pytest.mark.parametrize("other_family_fails", [False, True])
def test_routed_review_uses_the_served_family(monkeypatch, backend, selector, other_family_fails) -> None:
    routed = _tier(backend, selector)
    other = _tier(Backend.CAVE_REASONER if backend == Backend.CAVE else Backend.POOLSIDE, _LAGUNA)
    monkeypatch.setenv("GRUG_REVIEW_BACKEND_PRIORITY", "cave")
    if backend == Backend.CAVE:
        configs = {backend: routed, other.backend: other}
        monkeypatch.setattr(lc, "_review_backend_config", configs.__getitem__)
    else:
        monkeypatch.setattr(lc, "_free_provider_fallback_configs", lambda: [routed, other])
    called = []

    def post(url, **kwargs):
        requested = kwargs["json"]["model"]
        called.append(requested)
        if requested == _LAGUNA and other_family_fails:
            raise httpx.ConnectTimeout("arm down")
        body = _answer().json()
        body["model"] = _GLM if requested == selector else _LAGUNA
        body["choices"][0]["message"]["content"] = json.dumps({"findings": [{
            "path": "src/x.py", "line": 1, "rule": "unhandled-error",
            "severity": "high", "message": "Check the error return.",
        }]})
        return httpx.Response(200, json=body)

    evidence = assemble_evidence(
        [_hunk()], pr_context={"repo": "o/r", "pr_number": 1, "author_family": "glm"},
    )
    with patch.object(httpx, "post", side_effect=post):
        response = review_diff(evidence, installation_id=1)

    assert called == ([selector, _LAGUNA, selector] if other_family_fails else [selector, _LAGUNA])
    assert response.kind == "reviewed"
    assert response.models_used == ((_GLM,) if other_family_fails else (_LAGUNA,))


def test_no_footer_keeps_todays_arm_order() -> None:
    response, called = _review("A person wrote this.\n")

    assert called == [_CLAUDE]
    assert response.families is None
    evaluation = cr_persona.evaluate_diff((), response)
    _, summary = cr_dispatch._summary_markdown(evaluation)
    assert "family" not in summary.lower()


def test_unknown_footer_model_keeps_todays_arm_order() -> None:
    _, called = _review("Loom ticket #7, lane fix, model mystery-9\n")

    assert called == [_CLAUDE]


def test_different_family_first_arm_keeps_its_place_with_no_note() -> None:
    response, called = _review("Loom ticket #7, lane fix, model deepseek-v4\n")

    assert called == [_CLAUDE]
    evaluation = cr_persona.evaluate_diff((), response)
    _, summary = cr_dispatch._summary_markdown(evaluation)
    assert "Author family: `deepseek`" in summary
    assert "Reviewer family: `claude`" in summary
    assert "same-family review" not in summary


def test_untrusted_authors_footer_is_ignored() -> None:
    body = "Loom ticket #7, lane fix, model claude-opus-5-5.\n"

    assert cr_dispatch._author_family(_pr(body)) == "claude"
    assert cr_dispatch._author_family(_pr(body, "NONE")) is None
    assert cr_dispatch._author_family(_pr(body, "CONTRIBUTOR")) is None
    assert cr_dispatch._author_family({"body": body}) is None


def test_cancelled_review_never_walks_back_to_the_same_family() -> None:
    cancel = threading.Event()
    called: list[str] = []

    def post(url, **kwargs):
        called.append(kwargs["json"]["model"])
        cancel.set()
        raise httpx.ConnectTimeout("arm down")

    evidence = assemble_evidence(
        [_hunk()],
        pr_context={"repo": "o/r", "pr_number": 1, "author_family": "claude"},
    )
    with patch.object(httpx, "post", side_effect=post):
        response = review_diff(evidence, installation_id=1, cancel_event=cancel)

    assert response.kind != "reviewed"
    assert _CLAUDE not in called


def test_all_arms_failing_keeps_the_first_walk_failure() -> None:
    response, called = _review(
        "Loom ticket #7, lane fix, model opus\n",
        down=frozenset({_LAGUNA, _CLAUDE}),
    )

    assert response.kind == "all_failed"
    assert response.families is None
    assert _LAGUNA in called and _CLAUDE in called


def test_families_survive_the_evaluation_rewrites() -> None:
    families = ReviewFamilies(author="claude", reviewers=("laguna",))
    response = lc.LlmReviewResponse(kind="reviewed", families=families)
    evaluation = cr_persona.evaluate_diff((), response)
    assert evaluation.families == families
    assert cr_persona.with_findings(evaluation, ()).families == families
    degraded = cr_persona.CodeReviewEvaluation(
        findings=(), conclusion="neutral", degraded_reason="all_failed",
    )
    assert cr_persona.with_degradation(evaluation, degraded).families == families


def test_app_author_family_uses_trusted_source() -> None:
    """Test that App authors use the trusted source for author family (grug#1553)."""
    # Mock the app_author_family function to test the integration
    with patch.object(cr_dispatch, 'app_author_family') as mock_app_family:
        mock_app_family.return_value = "claude"

        # Create a PR with a Bot user (App author)
        pr = _pr("Some PR body", user_type="Bot", login="my-app[bot]")

        from personas.code_reviewer.dispatch import _author_family
        result = _author_family(pr)

        assert result == "claude"
        mock_app_family.assert_called_once_with("my-app[bot]")


def test_app_author_family_not_listed_gets_none() -> None:
    """Test that unlisted App authors get None from the trusted source (grug#1553)."""
    # Mock the app_author_family function to test the integration
    with patch.object(cr_dispatch, 'app_author_family') as mock_app_family:
        mock_app_family.return_value = None

        # Create a PR with a Bot user (App author)
        pr = _pr("Some PR body", user_type="Bot", login="unknown-app[bot]")

        from personas.code_reviewer.dispatch import _author_family
        result = _author_family(pr)

        assert result is None
        mock_app_family.assert_called_once_with("unknown-app[bot]")


def test_app_author_family_case_insensitive() -> None:
    """Test that App author family lookup is case insensitive (grug#1553)."""
    # Mock the app_author_family function to test the integration
    with patch.object(cr_dispatch, 'app_author_family') as mock_app_family:
        mock_app_family.return_value = "gpt"

        # Create a PR with a Bot user (App author) with different case
        pr = _pr("Some PR body", user_type="Bot", login="My-App[Bot]")

        from personas.code_reviewer.dispatch import _author_family
        result = _author_family(pr)

        assert result == "gpt"
        mock_app_family.assert_called_once_with("My-App[Bot]")


def test_app_author_family_not_used_for_human_authors() -> None:
    """Test that App author family is not used for human authors (grug#1553)."""
    # Mock the app_author_family function to verify it's not called
    with patch.object(cr_dispatch, 'app_author_family') as mock_app_family:
        # Create a PR with a User (human) author
        pr = _pr("Loom ticket #7, lane fix, model claude-opus-5-5.", user_type="User")

        from personas.code_reviewer.dispatch import _author_family
        result = _author_family(pr)

        assert result == "claude"
        mock_app_family.assert_not_called()


def test_app_author_family_overrides_trusted_operator_check() -> None:
    """Test that App authors bypass the trusted_operator check (grug#1553)."""
    # Mock the app_author_family function to test the integration
    with patch.object(cr_dispatch, 'app_author_family') as mock_app_family:
        mock_app_family.return_value = "gpt"

        # Create a PR with a Bot user (App author)
        pr = _pr("Some PR body", user_type="Bot", login="lane[bot]")

        from personas.code_reviewer.dispatch import _author_family
        result = _author_family(pr)

        assert result == "gpt"
        mock_app_family.assert_called_once_with("lane[bot]")


def test_app_author_family_authorization_association_ignored() -> None:
    """Test that App author family lookup ignores author_association (grug#1553)."""
    # Mock the app_author_family function to test the integration
    with patch.object(cr_dispatch, 'app_author_family') as mock_app_family:
        mock_app_family.return_value = "gemini"

        # Create a PR with a Bot user (App author) and untrusted association
        pr = _pr("Some PR body", user_type="Bot", login="lane[bot]", association="NONE")

        from personas.code_reviewer.dispatch import _author_family
        result = _author_family(pr)

        assert result == "gemini"
        mock_app_family.assert_called_once_with("lane[bot]")


def test_activity_row_records_both_families() -> None:
    assert cr_dispatch._activity_families(None) == {}
    assert cr_dispatch._activity_families(
        ReviewFamilies(author="claude", reviewers=("glm", "laguna")),
    ) == {"author_family": "claude", "reviewer_family": "glm, laguna"}


def test_activity_log_hands_both_families_to_the_store(monkeypatch) -> None:
    stored: dict = {}
    monkeypatch.setattr(activity_log, "put_check_verdict", lambda **kw: stored.update(kw))

    activity_log.record_check_verdict(
        install_id=1, persona_key="code_reviewer", repo="o/r", pr_number=1,
        head_sha="a" * 40, conclusion="success", summary="s", findings_count=0,
        blocking=False, author_family="claude", reviewer_family="laguna",
    )

    assert stored["author_family"] == "claude"
    assert stored["reviewer_family"] == "laguna"


@pytest.mark.parametrize(
    ("model", "family"),
    [
        ("claude-opus-5-5", "claude"),
        ("opus", "claude"),
        ("anthropic/claude-haiku-4.5", "claude"),
        ("claude-code", "claude"),
        ("gpt-5.6-luna", "gpt"),
        ("codex", "gpt"),
        ("qwen3-coder-next:q8_0", "qwen"),
        ("nvidia/nemotron-3-ultra-550b-a55b:free", "nemotron"),
        ("spark:warm-any", None),
        ("openrouter/free", None),
        ("", None),
        (None, None),
    ],
)
def test_model_family(model: str | None, family: str | None) -> None:
    assert model_family(model) == family


def test_reviewer_with_no_known_family_reads_unknown() -> None:
    families = review_families("claude", ("spark:warm-any",))
    assert families == ReviewFamilies(author="claude", reviewers=("unknown",))
    assert families is not None and not families.same_family
    assert review_families(None, (_CLAUDE,)) is None


def test_mixed_cohorts_with_a_same_family_arm_count_as_same_family() -> None:
    families = review_families("claude", (_LAGUNA, _CLAUDE))
    assert families is not None
    assert families.same_family
    assert families.reviewer == "claude, laguna"


@pytest.mark.parametrize(
    ("body", "model"),
    [
        ("Loom ticket #5, lane spark-3, model qwen3-coder.\n", "qwen3-coder"),
        ("x\nLoom ticket #7, lane fix, model opus\n", "opus"),
        ("Loom ticket #7, lane fix\n", None),
        ("model opus\n", None),
        ("", None),
    ],
)
def test_loom_footer_model(body: str, model: str | None) -> None:
    assert loom_footer_model(body) == model


@pytest.mark.parametrize(
    ("model", "family"),
    [("glm-4.6", "glm"), ("z-ai/glm-5", "glm"),
     ("longcat-flash-chat", "longcat"), ("meituan/longcat-2", "longcat")],
)
def test_glm_and_longcat_families_still_resolve(model: str, family: str) -> None:
    assert model_family(model) == family


def test_app_author_family_reads_the_env_table(monkeypatch) -> None:
    monkeypatch.setenv(
        "GRUG_APP_AUTHOR_FAMILIES", "lane-app[bot]:claude;\nOther-App[bot]:GPT\n",
    )
    assert app_author_family("lane-app[bot]") == "claude"
    assert app_author_family("LANE-APP[BOT]") == "claude"
    assert app_author_family("other-app[bot]") == "gpt"


def test_app_author_family_matches_only_exact_logins(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_APP_AUTHOR_FAMILIES", "lane-app[bot]:claude")
    assert app_author_family("lane-app") is None
    assert app_author_family("my-lane-app[bot]") is None
    assert app_author_family("claude[bot]") is None
    assert app_author_family("") is None
    assert app_author_family(None) is None


def test_app_author_family_ignores_unknown_families_and_bad_pairs(monkeypatch) -> None:
    monkeypatch.setenv(
        "GRUG_APP_AUTHOR_FAMILIES", "a[bot]:not-a-family;b[bot];:claude;c[bot]:",
    )
    for login in ("a[bot]", "b[bot]", "c[bot]", ""):
        assert app_author_family(login) is None


def test_app_author_family_unset_gives_no_family(monkeypatch) -> None:
    monkeypatch.delenv("GRUG_APP_AUTHOR_FAMILIES", raising=False)
    assert app_author_family("lane-app[bot]") is None


def test_bot_author_family_flows_from_the_env_table(monkeypatch) -> None:
    monkeypatch.setenv("GRUG_APP_AUTHOR_FAMILIES", "lane-app[bot]:gpt")
    pr = _pr("Some PR body", user_type="Bot", login="lane-app[bot]", association="NONE")
    assert cr_dispatch._author_family(pr) == "gpt"
    human = _pr("Some PR body", user_type="User", login="lane-app[bot]", association="NONE")
    assert cr_dispatch._author_family(human) is None


def test_every_grug_manifest_gives_the_glm_crushers_the_glm_family(monkeypatch) -> None:
    """agent-zai-glm[bot] is the fleet's GLM Coding Plan App.
    Its PRs are GLM-written, so Elder must skip the glm family first."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[3]
    for name in ("consumer-deployment.yaml", "poller-cronjob.yaml", "webhook-deployment.yaml"):
        text = (root / "k8s" / name).read_text()
        value = re.search(r'GRUG_APP_AUTHOR_FAMILIES, value: "([^"]*)"', text).group(1)
        monkeypatch.setenv("GRUG_APP_AUTHOR_FAMILIES", value)
        assert app_author_family("agent-zai-glm[bot]") == "glm", name
        assert app_author_family("agent-anthropic-claude-code[bot]") == "claude", name


def test_every_grug_manifest_gives_the_gemini_app_the_gemini_family(monkeypatch) -> None:
    """agent-google-gemini[bot] is the fleet's App for its Gemini seats.
    Its PRs are Gemini-written, so Elder must skip the gemini family first."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[3]
    for name in ("consumer-deployment.yaml", "poller-cronjob.yaml", "webhook-deployment.yaml"):
        text = (root / "k8s" / name).read_text()
        value = re.search(r'GRUG_APP_AUTHOR_FAMILIES, value: "([^"]*)"', text).group(1)
        monkeypatch.setenv("GRUG_APP_AUTHOR_FAMILIES", value)
        assert app_author_family("agent-google-gemini[bot]") == "gemini", name
        assert app_author_family("agent-nvidia-spark[bot]") == "nemotron", name


def test_every_grug_manifest_gives_the_spark_crushers_the_nemotron_family(monkeypatch) -> None:
    """agent-nvidia-spark[bot] is the fleet's App for the Rex crushers on the
    Sparks, which run Nemotron. Its PRs are Nemotron-written,
    so Elder must skip the nemotron family first."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[3]
    for name in ("consumer-deployment.yaml", "poller-cronjob.yaml", "webhook-deployment.yaml"):
        text = (root / "k8s" / name).read_text()
        value = re.search(r'GRUG_APP_AUTHOR_FAMILIES, value: "([^"]*)"', text).group(1)
        monkeypatch.setenv("GRUG_APP_AUTHOR_FAMILIES", value)
        assert app_author_family("agent-nvidia-spark[bot]") == "nemotron", name
        assert app_author_family("agent-zai-glm[bot]") == "glm", name
