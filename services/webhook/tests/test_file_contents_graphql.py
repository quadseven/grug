"""grug#2020: changed-file reads go through one GraphQL query.

One REST `contents` call per file was the largest spender of the
installation's hourly core budget. GraphQL is billed from a separate
budget, and one query reads every file at the ref. REST stays the fallback
for anything GraphQL cannot answer in full.
"""
from __future__ import annotations

import httpx
import pytest
from personas import review_publish as rp

# The shared conftest keeps every other test off the network by stubbing the
# transport; this module captures the real one at import, before fixtures run.
_real_post_graphql = rp._post_graphql


class _Rest:
    """Records REST `contents` reads and answers each with the path's text."""

    def __init__(self, missing: tuple[str, ...] = ()) -> None:
        self.paths: list[str] = []
        self.missing = missing

    def __call__(self, url: str, **kw: object) -> httpx.Response:
        path = url.split("/contents/", 1)[1]
        self.paths.append(path)
        request = httpx.Request("GET", url)
        if path in self.missing:
            return httpx.Response(404, request=request)
        return httpx.Response(200, text=f"rest:{path}", request=request)


class _GraphQL:
    """Answers the batched blob query from `blobs` (path -> object or None)."""

    def __init__(self, blobs: dict[str, dict | None]) -> None:
        self.blobs = blobs
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, token: str, query: str, variables: dict) -> dict:
        self.calls.append((query, variables))
        repo = {}
        for key, value in variables.items():
            if not key.startswith("e"):
                continue
            ref, _, path = value.partition(":")
            assert ref == "head-sha"
            repo["f" + key[1:]] = self.blobs.get(path)
        return {"repository": repo}


def _blob(text: str | None, *, binary: bool = False, truncated: bool = False) -> dict:
    return {"__typename": "Blob", "text": text, "isBinary": binary, "isTruncated": truncated}


@pytest.fixture
def rest(monkeypatch):
    fake = _Rest()
    monkeypatch.setattr(httpx, "get", fake)
    return fake


def test_many_files_read_with_one_graphql_query_and_no_rest_call(monkeypatch, rest):
    gql = _GraphQL({"a.py": _blob("A"), "b/c.py": _blob("C")})
    monkeypatch.setattr(rp, "_post_graphql", gql)

    out = rp.fetch_file_contents("tok", "o", "r", ("a.py", "b/c.py"), "head-sha")

    assert out == {"a.py": "A", "b/c.py": "C"}
    assert len(gql.calls) == 1
    assert rest.paths == []


def test_paths_travel_as_variables_not_query_text(monkeypatch, rest):
    """A path is repository content: it must never be spliced into the query."""
    gql = _GraphQL({'x"){evil}.py': _blob("X")})
    monkeypatch.setattr(rp, "_post_graphql", gql)

    rp.fetch_file_contents("tok", "o", "r", ('x"){evil}.py',), "head-sha")

    query, variables = gql.calls[0]
    assert "evil" not in query
    assert variables["e0"] == 'head-sha:x"){evil}.py'


def test_absent_file_is_skipped_like_a_rest_404(monkeypatch, rest):
    gql = _GraphQL({"a.py": _blob("A"), "gone.py": None})
    monkeypatch.setattr(rp, "_post_graphql", gql)

    out = rp.fetch_file_contents(
        "tok", "o", "r", ("a.py", "gone.py"), "head-sha", only_404_skips=True,
    )

    assert out == {"a.py": "A"}
    assert rest.paths == []


@pytest.mark.parametrize("blob", [
    _blob(None, binary=True),
    _blob("partial", truncated=True),
    {"__typename": "Tree"},
])
def test_blob_graphql_cannot_answer_in_full_falls_back_to_rest(monkeypatch, rest, blob):
    gql = _GraphQL({"a.py": _blob("A"), "odd": blob})
    monkeypatch.setattr(rp, "_post_graphql", gql)

    out = rp.fetch_file_contents("tok", "o", "r", ("a.py", "odd"), "head-sha")

    assert out == {"a.py": "A", "odd": "rest:odd"}
    assert rest.paths == ["odd"]


@pytest.mark.parametrize("failure", [
    httpx.HTTPStatusError(
        "boom",
        request=httpx.Request("POST", "https://api.github.com/graphql"),
        response=httpx.Response(502, request=httpx.Request("POST", "https://api.github.com/graphql")),
    ),
    httpx.ConnectError("down"),
    rp.GraphQLBlobsError(("RATE_LIMITED",)),
])
def test_graphql_failure_reads_every_file_over_rest(monkeypatch, rest, failure):
    def broken(token, query, variables):
        raise failure

    monkeypatch.setattr(rp, "_post_graphql", broken)

    out = rp.fetch_file_contents("tok", "o", "r", ("a.py", "b.py"), "head-sha")

    assert out == {"a.py": "rest:a.py", "b.py": "rest:b.py"}
    assert sorted(rest.paths) == ["a.py", "b.py"]


def test_missing_repository_reads_every_file_over_rest(monkeypatch, rest):
    monkeypatch.setattr(rp, "_post_graphql", lambda token, query, variables: {"repository": None})

    out = rp.fetch_file_contents("tok", "o", "r", ("a.py",), "head-sha")

    assert out == {"a.py": "rest:a.py"}


def test_large_uncapped_read_is_split_into_bounded_queries(monkeypatch, rest):
    paths = tuple(f"f{i}.py" for i in range(rp._GRAPHQL_BLOBS_PER_QUERY + 5))
    gql = _GraphQL({p: _blob(p) for p in paths})
    monkeypatch.setattr(rp, "_post_graphql", gql)

    out = rp.fetch_file_contents(
        "tok", "o", "r", paths, "head-sha", limit_to_context=False,
    )

    assert out == {p: p for p in paths}
    assert len(gql.calls) == 2
    assert rest.paths == []


def test_post_graphql_raises_on_an_errors_array(monkeypatch):
    def post(url, **kw):
        return httpx.Response(
            200, json={"errors": [{"type": "RATE_LIMITED", "message": "x"}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", post)

    with pytest.raises(rp.GraphQLBlobsError) as raised:
        _real_post_graphql("tok", "query{}", {})

    assert raised.value.types == ("RATE_LIMITED",)
