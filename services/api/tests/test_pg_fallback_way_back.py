"""The fallback lane's way back from job rows to SQS (#2260), end to end.

Real here: the producer, the switch reader, the job store, the worker, the
review handler and Postgres. Stand-ins: the parameter store and the queue
(moto), the model's answer and the publish to GitHub. So this shows what our
code does when the switch turns, not how the live services behave.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from moto import mock_aws

_SERVICES = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_SERVICES / "_shared"))

_TEST_DB = os.environ.get("GRUG_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not _TEST_DB,
    reason=(
        "GRUG_TEST_DATABASE_URL unset - the way-back test REQUIRES a real "
        "Postgres (CI provides a service container)"
    ),
)

INSTALL = 42
REPO = "cavetown/mammoth"
LANE = "/grug/elder-fallback-enabled"
ROWS = "/grug/elder-fallback-postgres-enabled"


@pytest.fixture()
def lane(monkeypatch):
    if "test" not in _TEST_DB.rsplit("/", 1)[-1]:
        pytest.fail("GRUG_TEST_DATABASE_URL database name must contain 'test'")
    monkeypatch.setenv("GRUG_DATABASE_URL", _TEST_DB)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("GRUG_FALLBACK_ENABLED_SSM", LANE)
    monkeypatch.setenv("GRUG_FALLBACK_POSTGRES_ENABLED_SSM", ROWS)
    # The lane lives in the webhook service; last on the path, so that no
    # module of the api is shadowed.
    monkeypatch.setattr(sys, "path", [*sys.path, str(_SERVICES / "webhook")])
    from adapters import pg_base

    pg_base.reset_pool_for_tests()
    with pg_base.get_pool().connection() as conn:
        conn.execute("TRUNCATE grug_fallback_job")
    with mock_aws():
        import secrets_loader

        cave_fallback = importlib.import_module("cave_fallback")
        ssm, sqs = boto3.client("ssm"), boto3.client("sqs")
        queue = sqs.create_queue(
            QueueName="grug-cave-jobs.fifo", Attributes={"FifoQueue": "true"},
        )["QueueUrl"]
        ssm.put_parameter(Name=LANE, Type="String", Value="true")
        monkeypatch.setattr(secrets_loader, "_ssm", ssm)
        monkeypatch.setattr(cave_fallback, "_sqs", sqs)
        monkeypatch.setattr(cave_fallback, "_JOBS_QUEUE_URL", queue)

        def turn(value: str) -> None:
            ssm.put_parameter(Name=ROWS, Type="String", Value=value, Overwrite=True)

        def fail_review(sha: str) -> bool:
            """Every model failed on this head: hand it to the lane."""
            return cave_fallback.enqueue_fallback(
                [cave_fallback.Hunk(path="a.py", body=f"+{sha}")],
                installation_id=INSTALL, repo=REPO, pr_number=7, head_sha=sha,
            )

        def queued() -> list[str]:
            """Take every job off the queue; their heads, oldest first."""
            heads = []
            while got := sqs.receive_message(
                QueueUrl=queue, MaxNumberOfMessages=10,
            ).get("Messages"):
                for message in got:
                    heads.append(json.loads(message["Body"])["request_id"].rsplit(":", 1)[1])
                    sqs.delete_message(
                        QueueUrl=queue, ReceiptHandle=message["ReceiptHandle"])
            return heads

        def rows() -> dict[str, str]:
            with pg_base.get_pool().connection() as conn:
                return dict(conn.execute(
                    "SELECT payload->>'head_sha', state FROM grug_fallback_job"
                ).fetchall())

        yield SimpleNamespace(
            ssm=ssm, turn=turn, fail_review=fail_review, queued=queued, rows=rows)
    pg_base.reset_pool_for_tests()


@pytest.fixture()
def worker(lane, monkeypatch):
    """The consumer's worker with its real handler; `published` is what would
    have gone to GitHub."""
    fallback_review = importlib.import_module("fallback_review")
    published: list[str] = []
    monkeypatch.setattr(fallback_review, "review_diff", lambda _evidence, _install: (
        SimpleNamespace(kind="reviewed", error=None, findings=[], model_name="owned")))
    monkeypatch.setattr(
        fallback_review, "publish_fallback_review",
        lambda *, head_sha, **_kw: published.append(head_sha))
    made = importlib.import_module("pg_fallback_worker").FallbackPgWorker(
        owner="consumer", handler=fallback_review.review_fallback_job)
    return SimpleNamespace(step=made.step, published=published)


def test_turning_the_switch_back_sends_the_next_job_to_the_queue_and_loses_none(
    lane, worker,
):
    lane.turn("false")
    assert lane.fail_review("before")
    assert lane.queued() == ["before"]
    assert lane.rows() == {}

    lane.turn("true")
    assert lane.fail_review("stored")
    assert lane.queued() == []
    assert lane.rows() == {"stored": "pending"}

    # The way back, with a job still stored and no restart in between.
    lane.turn("false")
    assert lane.fail_review("after")
    assert lane.rows() == {"stored": "pending"}

    # The worker finishes what is stored, whatever the switch says now.
    assert worker.step() is True
    assert lane.rows() == {"stored": "done"}
    assert worker.published == ["stored"]
    assert worker.step() is False
    assert lane.queued() == ["after"]


@pytest.mark.parametrize("broken", ["missing", "ture"])
def test_a_switch_that_cannot_be_read_is_the_way_back_too(lane, broken):
    lane.turn("true")
    if broken == "missing":
        lane.ssm.delete_parameter(Name=ROWS)
    else:
        lane.turn(broken)
    assert lane.fail_review("head")
    assert lane.queued() == ["head"]
    assert lane.rows() == {}
