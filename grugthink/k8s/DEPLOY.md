# Deploy grugthink on OKE

> **Automated:** `.github/workflows/grugthink.deploy.yml` runs on every push to
> `main` under `grugthink/**` (and via manual dispatch): it builds the arm64
> image, pushes it, checks the namespace exists, creates `grugthink-secrets`
> once, and applies the manifests. The private `infra` repo's ssm-secret-sync
> keeps `grugthink-llm-fallback` (the chat fallback keys, below) and the
> registry pull secret in sync from SSM. The steps below are the manual
> equivalent / reference. The tailnet host `<tailnet-host>` is served by the Caddy
> front in the private `infra` repo (reverse-proxy to
> `grugthink.grugthink.svc:8080`), never committed here.


grugthink v2 runs as one lightweight service on the OKE cluster: the multi-bot
manager + web dashboard, with chat/embeddings ALWAYS tried first on the
in-cluster **spark-gateway** (no SaaS in the common case). On a genuine
gateway failure/timeout, chat falls through a bounded, single-shot Poolside ->
OpenRouter fallback chain (see `bot/llm_clients.py`'s `_FALLBACK_TIMEOUT`
comment and `bot/prompts.py`'s `query_model`) - this is a last-resort valve,
not a second primary. You launch individual bots (Grug, Big Rob, ...) from the
dashboard at runtime. Bot-specific secrets (Discord tokens, session secret)
live in SSM under `/quadseven/grugthink/*`; the fallback LLM keys live under
the shared `/infra/llm/*` namespace grug's own webhook/consumer also read.

## 1. Build + push the image (arm64, to the cluster's registry)

```bash
export REGISTRY=<your-registry-host>   # same private registry grug's images use
```

```bash
TAG=$(git rev-parse --short HEAD)
docker buildx build --platform linux/arm64 \
  -t $REGISTRY/grugthink:$TAG --push .
```

(This is a normal light image now - no torch/ML base. Needs the registry push
credential + tailnet, same as grug's image build; in CI it belongs on the same
`check.image-build` path.)

## 2. Seed the Secrets from SSM

The deploy workflow runs none of this block. It only checks that the
namespace exists and creates `grugthink-secrets` once. On the hosted
cluster the namespace is provisioned with cluster admin rights, and
ssm-secret-sync owns `grugthink-llm-fallback` and `registry-pull`. The
commands below are the one-time manual reference for a cluster without
that sync, run as a cluster admin.

```bash
kubectl create namespace grugthink --dry-run=client -o yaml | kubectl apply -f -
kubectl create secret generic grugthink-secrets -n grugthink \
  --from-literal=SESSION_SECRET="$(aws ssm get-parameter \
      --name /quadseven/grugthink/session_secret --with-decryption \
      --query Parameter.Value --output text)" \
  --dry-run=client -o yaml | kubectl apply -f -

# Chat fallback keys (Poolside/OpenRouter) - same /infra/llm/* params grug's
# own webhook/consumer read. Empty is fine (runtime_config.py treats an unset
# key as "skip this fallback tier cleanly"), so this never blocks a deploy.
kubectl create secret generic grugthink-llm-fallback -n grugthink \
  --from-literal=POOLSIDE_API_KEY="$(aws ssm get-parameter \
      --name /infra/llm/poolside_api_key --with-decryption \
      --query Parameter.Value --output text 2>/dev/null || echo '')" \
  --from-literal=OPENROUTER_API_KEY="$(aws ssm get-parameter \
      --name /infra/llm/openrouter_api_key --with-decryption \
      --query Parameter.Value --output text 2>/dev/null || echo '')" \
  --dry-run=client -o yaml | kubectl apply -f -

# Copy grug's registry pull secret into the namespace:
kubectl get secret registry-pull -n grug -o yaml \
  | sed 's/namespace: grug/namespace: grugthink/' | kubectl apply -f -

# Optional: review-relay's read-only GitHub token (bot/review_relay.py -
# fetches the real Grug - Elder check-run for "grug review PR #N").
# checks:read scope only, deliberately separate from Hermes' broader
# GH_TOKEN. Skip this if the review-relay feature isn't wanted yet -
# it's optional:true in deployment.yaml and degrades to "Grug can't
# answer that yet" without it.
umask 077
token_file="$(mktemp)"
trap 'rm -f "$token_file"' EXIT
if ! aws ssm get-parameter \
      --name /quadseven/grugthink/github_checks_token --with-decryption \
      --query Parameter.Value --output text >"$token_file" 2>/dev/null; then
  : >"$token_file"
fi
kubectl create secret generic grugthink-github -n grugthink \
  --from-file=GRUGTHINK_GITHUB_CHECKS_TOKEN="$token_file" \
  --dry-run=client -o yaml | kubectl apply -f -
```

## 3. Pin image placeholders + apply

```bash
sed -e "s#REGISTRY_PLACEHOLDER#$REGISTRY#" \
    -e "s#TAG_PLACEHOLDER#$TAG#" k8s/deployment.yaml | kubectl apply -f -
kubectl rollout status deploy/grugthink -n grugthink
```

## 4. Reach the dashboard + launch bots

```bash
kubectl port-forward -n grugthink svc/grugthink 8080:8080
# open http://localhost:8080
```

In the dashboard: add each Discord bot token (they're in SSM at
`/quadseven/grugthink/discord_token_*`), pick a personality template
(Grug, Big Rob, ...), and Start. The gateway serves the LLM; the PVC persists
config + memory across restarts.

## Dashboard access and `DISABLE_OAUTH`

`deployment.yaml` sets `DISABLE_OAUTH=true`, so every caller of the API is
treated as the admin. That is allowed in production only while the
`grugthink` Service stays cluster-internal (ClusterIP, no Ingress or
LoadBalancer) and the only outside path is the reverse proxy on the private
network. Decision recorded on grug#1631.

What this still protects without a login:

- No config read returns a secret. `GET /api/config` and
  `GET /api/admin/settings` pass through `api/redaction.py`, which masks
  every bot token, API key, the OAuth client secret and the session secret
  as `***REDACTED***`; a settings save that sends the mask back keeps the
  stored value.
- There is no unauthenticated debug or test route; the route list sits
  behind the admin dependency.

To require Discord login instead, set `DISABLE_OAUTH` to `false` and seed
`DISCORD_CLIENT_ID` and `DISCORD_CLIENT_SECRET`. Do that before exposing
the Service any wider than above.

## Notes

- Chat fallback (Poolside/OpenRouter): bounded, single-shot, short-timeout -
  only engages when the spark-gateway primary produces nothing usable. Set
  `GEMINI_API_KEY` on the Deployment to also enable Gemini as a final bonus
  tier (query_gemini_api already exists and handles "not configured"
  cleanly on its own). See `bot/prompts.py`'s `query_model` and
  `bot/llm_clients.py`'s `_FALLBACK_TIMEOUT` comment for the full
  worst-case-time math and the incident that motivated single-shot,
  short timeouts here.
- LLM model: set `GRUGTHINK_LLM_MODEL` / `GRUGTHINK_EMBED_MODEL` on the
  Deployment if the gateway serves different model names. Make sure the gateway
  has an embedding model pulled (e.g. `nomic-embed-text`) for semantic memory;
  without it, memory degrades to keyword search (never crashes).
- OAuth login is disabled (`DISABLE_OAUTH=true`) - the dashboard is
  network-isolated (port-forward / tailnet). To require Discord login, set
  `DISABLE_OAUTH=false` and add `DISCORD_CLIENT_ID`/`DISCORD_CLIENT_SECRET`.
- Task relay to Hermes (`bot/task_relay.py`, `bot/review_relay.py`) is
  fail-closed/fail-safe by design - it does nothing until both
  `TASK_RELAY_ALLOWED_USER_IDS` (comma-separated Discord user IDs
  authorized to trigger a relay) and `HERMES_BOT_USER_ID` (Hermes' own
  Discord user ID, so a reply is only trusted if it's verifiably from
  Hermes) are set on the Deployment. It also needs
  `TASK_RELAY_REPO_CHANNELS` (comma-separated `repo=channel_id` pairs,
  copied from Hermes' own Discord channel config): no repo resolves
  without it, and it stays out of this public repo because it names
  private repos and channel IDs. Also needs Grug's Discord role
  granted visibility + send permission on the per-repo channels under
  the "GitHub" category - the same one-time step already done for
  Hermes. See the module docstrings for the full security model.
- `readOnlyRootFilesystem: true` is set, so the container writes only to
  `/data` (the PVC) and `/tmp` (an emptyDir). Personalities created through
  the API are written to `$GRUGBOT_DATA_DIR/personalities` (`/data/personalities`
  here), or to `GRUGTHINK_PERSONALITIES_DIR` when set; the image's own
  `/app/personalities` is read-only and loads first.
