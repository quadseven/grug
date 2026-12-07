"""Cloudflare → AWS shared-secret provisioning (parent #173).

Generates a random SSM SecureString that both the CF edge Transform Rule
(declared in the infra Cloudflare stack) and the service
middleware (sibling slice #233) consume. Sourcing both sides from one
SSM param means rotation = bump `keepers["version"]` then `pulumi up`,
then update the Transform Rule's value in the infra Cloudflare stack.

**Rotation ordering trap:** `pulumi up` updates the SSM value
immediately. Pods re-read at next restart. The edge Transform Rule only
updates when the infra Cloudflare stack is deployed with the new value.
Requests get 401 between the two steps. Sibling slice #233 documents the
full runbook.
"""
from __future__ import annotations

from dataclasses import dataclass

import pulumi
import pulumi_aws as aws
import pulumi_random as random


@dataclass(frozen=True, slots=True)
class CfSharedSecretBundle:
    """`ssm_parameter` duck-types as `GetParameterResult` (exposes `.arn`
    + `.name`), so it can be passed wherever an SSM secret reference is
    expected. `secret_value` is the raw random string, marked secret —
    surfaced so the infra Cloudflare stack can set it in the edge
    Transform Rule.
    """
    ssm_parameter: aws.ssm.Parameter
    secret_value: pulumi.Output[str]


def create(*, name: str = "grug-cf-shared-secret") -> CfSharedSecretBundle:
    """Provision the SSM SecureString backing the CF→AWS auth boundary."""
    # Excluding upper + special keeps the value round-trippable through
    # SSM + CF Transform Rule values without escaping.
    random_value = random.RandomPassword(
        f"{name}-value",
        length=64,
        special=False,
        upper=False,
        # Bump version + pulumi up = the random provider replaces the
        # resource. Without `keepers`, every up would re-roll the value.
        keepers={"version": "v1"},
    )

    param = aws.ssm.Parameter(
        f"{name}-ssm",
        name="/grug/cf-shared-secret",
        type="SecureString",
        # Explicit Output.secret wrap guarantees secret-marking on the
        # Parameter value even if a future provider version drops the
        # marker from RandomPassword.result.
        value=pulumi.Output.secret(random_value.result),
        description=(
            "CF→AWS auth-boundary shared secret. The CF edge Transform Rule sets the "
            "value as X-Grug-CF-Secret; the services validate it via "
            "middleware. Rotation: bump RandomPassword.keepers.version, "
            "pulumi up, then update the Transform Rule in the infra "
            "Cloudflare stack."
        ),
        tags={
            "managed_by": "pulumi",
            "scope": "grug",
            "purpose": "cf-auth-boundary",
        },
    )

    return CfSharedSecretBundle(
        ssm_parameter=param,
        secret_value=random_value.result,
    )
