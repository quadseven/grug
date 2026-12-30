"""What Grug says in a public repo names nothing private."""

import ask_job
import httpx
import public_text
import pytest
import rerun

HOST = "usr" + "-demo-gpu-box1"
ADDRESS = "10.20" + ".30.40"
TICKET = "hidden" + "#12"
PUBLIC_TICKET = "open-one" + "#3"


def _private(repo: str) -> bool | None:
    return {"o/r": False, "o/open-one": False, "o/hidden": True}.get(repo)


def _mask(text: str) -> str:
    return public_text.mask(text, repo="o/r", private=_private)


@pytest.mark.parametrize("private", [HOST, ADDRESS, TICKET, "o/" + TICKET, "o/unread" + "#4"])
def test_a_private_name_is_taken_out_and_the_rest_stays(private):
    said = _mask(f"line one\nthe name `{private}` was replaced\n")
    assert private not in said
    assert said.startswith("line one\nthe name `") and said.endswith("` was replaced\n")


def test_every_private_name_on_a_line_goes():
    said = _mask(f"{HOST} and {ADDRESS} and {TICKET} and {HOST}")
    assert not any(name in said for name in (HOST, ADDRESS, TICKET))


@pytest.mark.parametrize("fine", ["#7", "r#7", "o/r#7", PUBLIC_TICKET, "o/" + PUBLIC_TICKET,
                                  "https://github.com/quadseven/r/pull/7", "version 10.2.3", "a plain sentence"])
def test_what_is_public_stays(fine):
    text = f"see {fine} for it"
    assert public_text.mask(text, repo="quadseven/r" if "quadseven" in fine else "o/r", private=lambda r: _private(
        r.replace("quadseven/", "o/"))) == text


def test_a_private_repo_named_alone_goes():
    said = _mask("from o/hidden, o/unread and o/open-one to o/r. The path o/r/a.py and web/hidden stay.")
    assert said == f"from {public_text.REPO}, {public_text.REPO} and o/open-one to o/r. The path o/r/a.py and web/hidden stay."


def test_a_link_into_a_private_repo_goes():
    link = "https://github.com/quadseven/" + "hidden/blob/main/a.py"
    said = public_text.mask(f"see [it]({link}) now", repo="quadseven/r", private=lambda r: r != "quadseven/r")
    assert "hidden" not in said and said.endswith(") now")


def test_a_marker_in_the_text_waives_nothing():
    # The scanner's own marker is for a file's author. An answer is written by a model.
    assert HOST not in _mask(f"{HOST} leak-guard" + "-allow")


def test_many_names_ask_github_only_so_often():
    asked = []
    text = " ".join(f"o/repo-{n}x#{n}" for n in range(1, 60))
    said = public_text.mask(text, repo="o/r", private=lambda repo: asked.append(repo) or False)
    assert len(asked) == public_text.MAX_REPOS
    assert said.count("#") == public_text.MAX_REPOS  # the ones not asked about are taken out


class _GitHub:
    def __init__(self, monkeypatch, *, private, answer):
        self.said: list[str] = []

        def get(_token, url):
            if private is None:
                raise httpx.ConnectError("down")
            return {"private": private if url.endswith("/repos/o/r") else True, "labels": [], "body": ""}

        for module in (ask_job, rerun):
            monkeypatch.setattr(module, "with_install_token_retry", lambda _i, fn: fn("tok"))
            monkeypatch.setattr(module, "_gh_get", get)
        monkeypatch.setattr(ask_job, "_gh_get_text", lambda *_a, **_k: "diff")
        monkeypatch.setattr(ask_job, "_gh_post", lambda _t, _u, body: self.said.append(body["body"]) or {"id": 5})
        monkeypatch.setattr(ask_job, "_gh_patch", lambda _t, _u, body: self.said.append(body["body"]))
        monkeypatch.setattr(ask_job, "_comment_react", lambda *_a: 0)
        monkeypatch.setattr(ask_job, "_comment_unreact", lambda *_a: None)
        monkeypatch.setattr("llm_client.answer_pr_question", lambda *_a, **_k: answer)


@pytest.mark.parametrize("private", [False, None])
def test_an_answer_and_its_question_are_clean_in_a_public_repo(monkeypatch, private):
    # A repo whose visibility cannot be read counts as public here.
    gh = _GitHub(monkeypatch, private=private, answer=f"it renames {HOST}")
    # The name stands across the cut of a long question: it is taken out first.
    result = ask_job.run_ask(2, "o/r", 7, "x" * (280 - 8) + f" {HOST} ?")
    assert result == "answered"
    assert len(gh.said) == 2 and "Grug thinking" in gh.said[0]
    assert not any("usr" + "-" in text for text in gh.said)
    assert "it renames " in gh.said[1]


def test_a_private_repo_keeps_its_names(monkeypatch):
    gh = _GitHub(monkeypatch, private=True, answer=f"it renames {HOST}")
    ask_job.run_ask(2, "o/r", 7, f"what is {HOST}?")
    assert gh.said[0].startswith(f"> what is {HOST}?") and HOST in gh.said[1]


def test_an_answer_that_cannot_be_checked_is_not_posted(monkeypatch):
    gh = _GitHub(monkeypatch, private=False, answer=f"it renames {HOST}")
    real = public_text.mask

    def broken(text, **kw):
        if "renames" in text:
            raise RuntimeError("no rules")
        return real(text, **kw)

    monkeypatch.setattr(public_text, "mask", broken)
    assert ask_job.run_ask(2, "o/r", 7, "why?") == "ask_failed"
    assert ask_job._ASK_TIRED in gh.said[-1] and not any(HOST in text for text in gh.said)
