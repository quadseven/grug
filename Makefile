# grug — local dev + Pulumi entry points
#
# Most common:
#   make test               — all tests (no AWS calls)
#   make webhook-test       — webhook unit tests
#   make api-test           — api unit tests
#   make chief-check REPO=owner/name BODY=pr.md (or PR=N)
#                           - run Chief's Hunt Plan checks before opening a PR
#   make pulumi-preview     — preview infra changes (read-only)
#   make pulumi-up          — apply infra changes (interactive confirm)
#
# Slice 10 (#31) — disaster-recovery proof:
#   make tear-down          — destroy dev stack (DESTRUCTIVE; ~5min)
#   make rebuild            — destroy + pulumi up (AWS infra) + deploy.k8s.yml
#                             (build+apply pods) + workers + reseed + smoke
#   make smoke              — quick prod-shape smoke test (read-only)

.PHONY: test webhook-test api-test pg-test pulumi-preview pulumi-up \
        tear-down rebuild smoke seed-admin docker-build-webhook sast-benchmark \
        sast-candidate-counts review-latency elder-eval elder-eval-column elder-eval-races \
        scripts-test review-lint chief-check lane-review-metrics

# Admin seed values — the row (re)installed after a tear-down so the
# allowlist gate works on the first PR after rebuild. NO DEFAULTS on
# purpose: a fork that ran this with the maintainer's hardcoded GitHub id
# would seed the upstream owner as the lifetime admin of the fork's own
# database (an accidental backdoor). You MUST supply your own via env:
#   GRUG_DATABASE_URL=postgresql://... GRUG_ADMIN_USER_ID=12345 GRUG_ADMIN_LOGIN=you GRUG_ADMIN_INSTALL_ID=678 make seed-admin
# Public apex domain the smoke target probes: GRUG_DOMAIN, else the Pulumi
# stack file (see scripts/deploy_config.sh; GRUG_STACK picks the stack).
DOMAIN ?= $(shell bash scripts/deploy_config.sh domain)

GRUG_ADMIN_USER_ID ?=
GRUG_ADMIN_LOGIN   ?=
GRUG_ADMIN_INSTALL_ID ?=
GRUG_DATABASE_URL ?=

test: webhook-test api-test scripts-test

# scripts/ tests (promotion decision #498 + enforcement migration). Was
# NEVER wired into CI before #498 - a test that never runs is fiction.
# psycopg because chief_check imports Chief's persona, whose publish seam
# pulls the activity log's Postgres store in at import time.
#
# It ends with review-lint, so CI's scripts-test step and `make test` both
# fail on an Elder lint finding before Elder sees the PR.
scripts-test:
	uv run --python 3.13 --with pytest --with boto3 --with moto --with httpx --with pyjwt --with cryptography --with pyyaml --with 'psycopg[binary,pool]' pytest scripts/tests/ tests/ -q --durations=20
	$(MAKE) review-lint

# Elder's own lint selection (ruff S, B, ASYNC from lint.py) on the lines
# this change adds against origin/main; existing findings never fail it.
# A suppression needs a reason: `# noqa: S310 - fixed https URL`.
review-lint:
	uv run -q --python 3.13 --no-project python scripts/review_lint.py

# Chief's Hunt Plan checks on a PR body, before the PR exists (#1327). Same
# evaluator Chief runs; reads tickets with your gh login. Exit 1 = Chief
# would hold the PR.
#   make chief-check REPO=owner/name BODY=pr.md
#   make chief-check REPO=owner/name PR=123
chief-check:
	@if [ -z "$(REPO)" ] || { [ -z "$(BODY)" ] && [ -z "$(PR)" ]; }; then \
		echo "usage: make chief-check REPO=owner/name BODY=pr.md  (or PR=N)"; exit 2; fi
	uv run --python 3.13 --with httpx --with pyjwt --with cryptography --with boto3 --with 'psycopg[binary,pool]' \
		python scripts/chief_check.py --repo $(REPO) $(if $(PR),--pr $(PR),--body-file $(BODY))

# Read-only review metrics for lane PRs opened in a UTC date window.
#   make lane-review-metrics REPO=owner/name SINCE=2026-10-01 UNTIL=2026-11-01
lane-review-metrics:
	@python3 scripts/lane_review_metrics.py --repo "$(REPO)" --since "$(SINCE)" --until "$(UNTIL)"

# webhook-test / api-test are hermetic against your ~/.aws: the shared
# conftest pins fake AWS keys at import (#1340), so no extra env is needed.
webhook-test:
	@if [ -n "$$CI" ] && [ -z "$$GRUG_TEST_DATABASE_URL" ]; then \
		echo "FATAL: store-backed tests would SKIP in CI (GRUG_TEST_DATABASE_URL unset) - a skipped gate is a silent pass (audit H4)"; exit 1; fi
	@if [ -n "$$CI" ] && ! command -v opengrep >/dev/null 2>&1 && ! command -v semgrep >/dev/null 2>&1; then \
		echo "FATAL: SAST engine-backed rule tests (test_sast_rules.py, test_sast.py) would SKIP in CI (no opengrep/semgrep on PATH) - a skipped gate is a silent pass, the same shape as the ruff evidence layer sitting dead for weeks (#859)"; exit 1; fi
	cd services/webhook && uv run --python 3.13 --with pytest --with httpx --with pyjwt --with cryptography --with boto3 --with moto --with 'fastapi>=0.115,<0.120' --with 'psycopg[binary,pool]' --with 'ddtrace>=3.5,<4' --with 'datadog-lambda>=6.107,<7' --with 'ruff>=0.16,<0.17' pytest tests/ -q --durations=20

api-test:
	@if [ -n "$$CI" ] && [ -z "$$GRUG_TEST_DATABASE_URL" ]; then \
		echo "FATAL: store-backed tests would SKIP in CI (GRUG_TEST_DATABASE_URL unset) - a skipped gate is a silent pass (audit H4)"; exit 1; fi
	cd services/api && uv run --python 3.13 --with pytest --with httpx --with pyjwt --with cryptography --with boto3 --with moto --with pydantic --with 'fastapi>=0.115,<0.120' --with 'psycopg[binary,pool]' pytest tests/ -q --durations=20

# Real-Postgres store tests (#354). REQUIRE a reachable Postgres via
# GRUG_TEST_DATABASE_URL (CI: workflow service container) - they skip
# loudly otherwise; sqlite stand-ins are banned for these semantics.
pg-test:
	@if [ -n "$$CI" ] && [ -z "$$GRUG_TEST_DATABASE_URL" ]; then \
		echo "FATAL: pg tests would SKIP in CI (GRUG_TEST_DATABASE_URL unset) - a skipped gate is a silent pass (audit H4)"; exit 1; fi
	cd services/api && uv run --python 3.13 --with pytest --with "psycopg[binary,pool]" --with boto3 --with cryptography pytest tests/test_pg_rerun_job_store.py tests/test_pg_learn_shadow_store.py tests/test_pg_fallback_job_store.py tests/test_pg_stores.py -q -rs --durations=20

pulumi-preview:
	cd infra/pulumi && uv sync && pulumi preview --stack dev

pulumi-up:
	cd infra/pulumi && uv sync && pulumi up --stack dev

# DESTRUCTIVE. Wipes the AWS-side infra in Pulumi state: KMS CMK (7-day
# deletion delay), SQS queues + DLQs, S3 cave bucket, IAM users/role, DD
# monitors/dashboard/RUM, and the legacy DDB table (pre-#354 data; unused).
# It does NOT touch the Kubernetes workloads (applied by deploy.k8s.yml,
# not Pulumi), the Postgres store (grug_kv lives outside this state and
# survives - hence the post-rebuild re-seed), or the GitHub App config +
# SSM secrets (registered at github.com / AWS SSM, not in Pulumi state).
tear-down:
	@echo ">> tear-down: destroying dev stack (CTRL-C now to abort)"
	@sleep 5
	cd infra/pulumi && pulumi destroy --stack dev --yes

# Round-trip verifier per Slice 10 #31, post-#354 (k8s). Steps:
#   1. tear-down (pulumi destroy --stack dev) — AWS infra only
#   2. pulumi up - recreate the AWS infra (SSM refs, KMS, SQS, S3, IAM).
#      No ECR/bootstrap-image dance: the app no longer runs on Lambda.
#   3. trigger deploy.k8s.yml to build + push the arm64 images, seed the
#      in-cluster Secrets, and `kubectl apply -k k8s/`.
#      NOTE: deploy.k8s.yml only runs on `main` (or workflow_dispatch from
#      main) — run `make rebuild` from main for the app redeploy to fire.
#   4. CF Workers re-deploy + admin USER# + INST# re-seed (Slice 5 #26
#      allowlist gate requires at least one allowlisted user before any
#      PR check).
#   5. smoke test all three public URLs.
rebuild: tear-down
	@echo ">> step 2/5: pulumi up - recreate AWS infra (SSM/KMS/SQS/S3/IAM)"
	cd infra/pulumi && pulumi up --stack dev --yes
	@echo ">> step 3/5: trigger deploy.k8s.yml — build+push images, apply k8s/"
	gh workflow run deploy.k8s.yml --ref $$(git branch --show-current)
	@echo ">>   waiting for run to start..."
	@sleep 10
	@RUN_ID=$$(gh run list --workflow=deploy.k8s.yml --branch=$$(git branch --show-current) --limit=1 --json databaseId --jq '.[0].databaseId'); \
	  echo ">>   following run $$RUN_ID"; \
	  gh run watch $$RUN_ID --exit-status
	@echo ">> step 4/5: CF Workers re-deploy + admin re-seed"
	bash infra/cloudflare/deploy.sh
	$(MAKE) seed-admin
	@echo ">> step 5/5: smoke test"
	$(MAKE) smoke
	@echo ">> rebuild complete."

# Seed the initial admin USER# row (and optional INST# row) in Postgres.
# Requires explicit GRUG_ADMIN_USER_ID, GRUG_ADMIN_LOGIN, and GRUG_DATABASE_URL
# (no defaults — see fork-safety note above).
seed-admin:
	@test -n "$(GRUG_ADMIN_USER_ID)" || { echo "FATAL: set GRUG_ADMIN_USER_ID to YOUR own GitHub numeric user ID before seeding admin" >&2; exit 2; }
	@test -n "$(GRUG_ADMIN_LOGIN)" || { echo "FATAL: set GRUG_ADMIN_LOGIN to YOUR own GitHub login before seeding admin" >&2; exit 2; }
	@test -n "$(GRUG_DATABASE_URL)" || { echo "FATAL: set GRUG_DATABASE_URL (Postgres connection string) before seeding admin" >&2; exit 2; }
	GRUG_DATABASE_URL="$(GRUG_DATABASE_URL)" uv run --python 3.13 --with 'psycopg[binary]' python infra/scripts/seed-admin.py \
	  --github-user-id "$(GRUG_ADMIN_USER_ID)" \
	  --login "$(GRUG_ADMIN_LOGIN)" \
	  $(if $(GRUG_ADMIN_INSTALL_ID),--install-id "$(GRUG_ADMIN_INSTALL_ID)")

# Read-only smoke. Asserts public URLs respond as expected.
smoke:
	@echo ">> smoke: webhook /livez"
	@curl -sf -o /dev/null -w "  https://webhook.$(DOMAIN)/livez → %{http_code}\n" https://webhook.$(DOMAIN)/livez
	@echo ">> smoke: api /livez"
	@curl -sf -o /dev/null -w "  https://api.$(DOMAIN)/livez → %{http_code}\n" https://api.$(DOMAIN)/livez
	@echo ">> smoke: api /api/v1/health"
	@curl -sf -o /dev/null -w "  https://api.$(DOMAIN)/api/v1/health → %{http_code}\n" https://api.$(DOMAIN)/api/v1/health
	@echo ">> smoke: splash"
	@curl -sf -o /dev/null -w "  https://$(DOMAIN) → %{http_code}\n" https://$(DOMAIN)
	@echo ">> smoke: webhook HMAC reject (unsigned POST must return 401)"
	@code=$$(curl -s -o /dev/null -w "%{http_code}" \
	  -X POST https://webhook.$(DOMAIN)/webhook/github -H 'Content-Type: application/json' -d '{}'); \
	  if [ "$$code" = "401" ]; then \
	    echo "  POST /webhook/github (no sig) → 401 ✓"; \
	  else \
	    echo "  POST /webhook/github (no sig) → $$code ✗ (expected 401)"; \
	    exit 1; \
	  fi

docker-build-webhook:
	docker buildx build --platform linux/arm64 \
		--tag grug-webhook:local \
		--build-arg SERVICE=webhook \
		-f services/Dockerfile services

# SAST benchmark / eval harness (#399, ADR-0006). Measures Elder's vuln
# recall+precision per backend over the committed corpus. Makes REAL backend
# calls (free OpenRouter/Poolside keys; Cave needs the tailnet) - set
# GRUG_BENCH_{OPENROUTER,POOLSIDE}_KEY and/or GRUG_BENCH_CAVE_URL+MODEL.
#   make sast-benchmark              # print report
#   make sast-benchmark ARGS=--record  # write baseline.json
#   make sast-benchmark ARGS=--check   # exit 1 on regression vs baseline
# The pure scoring core is covered by `make webhook-test` (no LLM, no keys).
sast-benchmark:
	cd services/webhook && PYTHONPATH=../_shared uv run --python 3.13 --with httpx --with pyjwt --with cryptography \
		--with boto3 --with 'psycopg[binary,pool]' --with 'ddtrace>=3.5,<4' \
		--with 'datadog-lambda>=6.107,<7' python -m sast_benchmark $(ARGS)

# Count planted SAST fixtures by language before exploitability judging.
# Requires opengrep on PATH; this reports candidates, not Guard findings.
sast-candidate-counts:
	cd services/webhook && PYTHONPATH=../_shared uv run --python 3.13 --with httpx --with pyjwt --with cryptography \
		--with boto3 --with 'psycopg[binary,pool]' --with 'ddtrace>=3.5,<4' \
		--with 'datadog-lambda>=6.107,<7' python sast_candidate_counts.py

# Elder review latency harness (#648). Live long-prefill concurrency sweep;
# pure core is covered by webhook unit tests. Requires GRUG_BENCH_CAVE_URL+MODEL.
#   make review-latency
#   make review-latency ARGS='--levels 1,2,4 --json /tmp/lat.json'
review-latency:
	cd services/webhook && PYTHONPATH=../_shared uv run --python 3.13 --with httpx \
		python -m review_latency $(ARGS)

# Elder replay eval harness (#361 slice 2, #537). Replays Elder over the
# committed review-ledger corpus and scores catch-rate vs noise per class -
# NOT a per-PR gate; model replay makes REAL backend calls (free OpenRouter/Poolside
# keys; Cave needs the tailnet) - set GRUG_BENCH_{OPENROUTER,
# POOLSIDE}_KEY and/or GRUG_BENCH_CAVE_URL+MODEL. Mirrors sast-benchmark
# above; this harness had no make target before, which is part of why the
# on-demand CI job (benchmark.elder-eval.yml) had a run count of zero.
#   make elder-eval                # print report
#   make elder-eval ARGS=--record  # write baseline.json
#   make elder-eval ARGS=--check   # exit 1 on regression vs baseline
#   make elder-eval ARGS='--verify-only INSTALLATION_ID'  # count captured findings
# The pure corpus/scoring core is covered by `make webhook-test` (no LLM).
elder-eval:
	cd services/webhook && PYTHONPATH=../_shared uv run --python 3.13 --with httpx --with pyjwt --with cryptography \
		--with boto3 --with pyyaml --with 'psycopg[binary,pool]' --with 'ddtrace>=3.5,<4' \
		--with 'datadog-lambda>=6.107,<7' python -m elder_eval $(ARGS)

# Elder integer-column/datetime fixture (#1493). Replays the synthetic
# reviewed head through Elder's shipped prompt on demand; the pure core is
# covered by `make webhook-test` (no LLM). Makes REAL backend calls - set
# GRUG_BENCH_{OPENROUTER,POOLSIDE}_KEY and/or GRUG_BENCH_CAVE_URL+MODEL.
#   make elder-eval-column
elder-eval-column:
	cd services/webhook && PYTHONPATH=../_shared uv run --python 3.13 --with httpx --with pyjwt --with cryptography \
		--with boto3 --with 'psycopg[binary,pool]' --with 'ddtrace>=3.5,<4' \
		--with 'datadog-lambda>=6.107,<7' python -m elder_eval.column_type_mismatch $(ARGS)

# Elder state-and-concurrency race cases (#2149). Replays each race case and
# control through Elder's shipped prompt on demand; the pure core is covered
# by `make webhook-test` (no LLM). Makes REAL backend calls - set
# GRUG_BENCH_{OPENROUTER,POOLSIDE}_KEY and/or GRUG_BENCH_CAVE_URL+MODEL.
#   make elder-eval-races                # print the per-case result
#   make elder-eval-races ARGS=--record  # write races_baseline.json
#   make elder-eval-races ARGS=--check   # exit 1 on regression vs baseline
#   make elder-eval-races ARGS=--scan-check  # score the shipped scan arm
#       against the written targets and the recorded baseline; no backend
elder-eval-races:
	cd services/webhook && PYTHONPATH=../_shared uv run --python 3.13 --with httpx --with pyjwt --with cryptography \
		--with boto3 --with pyyaml --with 'psycopg[binary,pool]' --with 'ddtrace>=3.5,<4' \
		--with 'datadog-lambda>=6.107,<7' python -m elder_eval.races $(ARGS)

# Elder repo-guideline effect fixture (#1481). Uses the bench backend twice,
# once without the guideline and once with it. Live results are recorded only
# by --record; --check requires a changed outcome matching the baseline.
elder-eval-guideline:
	cd services/webhook && PYTHONPATH=../_shared uv run --python 3.13 --with httpx --with pyjwt --with cryptography \
		--with boto3 --with 'psycopg[binary,pool]' --with 'ddtrace>=3.5,<4' \
		--with 'datadog-lambda>=6.107,<7' python -m elder_eval.guideline_effect $(ARGS)
