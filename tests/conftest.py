"""Hermetic pytest bootstrap for root tests/ (mirrors services/_shared/grug_shared_conftest.py).

Modules imported during collection (such as services/_shared/secrets_loader.py)
construct boto3 clients at import time. Pinning fake AWS credentials and region
at conftest import keeps `make scripts-test` hermetic when AWS_DEFAULT_REGION
is unset or an ambient developer AWS profile is exported.
"""

from __future__ import annotations

import os

os.environ.pop("AWS_CONFIG_FILE", None)
for _var in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN"):
    os.environ.pop(_var, None)
os.environ["AWS_ACCESS_KEY_ID"] = "testing"
# Moto's documented fake value, matching check.python.yml and grug_shared_conftest.py.
os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"  # noqa: S105 - fake test secret
os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
