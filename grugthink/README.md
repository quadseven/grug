# GrugThink

**Adaptable Discord Personality Engine** - the Discord home of Grug.

GrugThink is a Discord bot platform that gives each server its own evolving
personality (Grug the caveman, and others), managed through a web dashboard. It
lives here in the `grug` monorepo alongside the code-review Elder so the two
Grugs can eventually talk to each other.

## What's here

- `src/grugthink/` - core Python package: the Discord bots, API server, bot
  manager, personality engine, and storage.
- `personalities/` - character definitions (`grug.yaml`, `big_rob.yaml`, ...).
  Each is a self-contained personality: emotions, speech patterns, catchphrases.
- `web/` - the management dashboard (start/stop/configure bots, tokens, logs).
- `docker/` - container build for running the platform.
- `tests/` - unit + integration tests.
- `*.example` config - `.env.example`, `grugthink_config.yaml.example`. Copy
  these and fill in your own tokens/keys; nothing real is committed.

## Quick start

```bash
cp grugthink_config.yaml.example grugthink_config.yaml
# edit grugthink_config.yaml: Discord bot token(s), an LLM API key, and the
# Discord OAuth settings for the dashboard.
pip install -r requirements.txt

# Single-bot mode (default; reads DISCORD_TOKEN and env vars)
python grugthink.py

# Multi-bot mode with web dashboard (GRUGTHINK_CONFIG_PATH defaults to /data/grugthink_config.yaml)
GRUGTHINK_CONFIG_PATH=./grugthink_config.yaml python grugthink.py multi-bot
```

Use `grugthink.py` (which adds `src/` to `sys.path`) or the `docker/` image to run the platform. In multi-bot mode, set `GRUGTHINK_CONFIG_PATH` to point at your local config file instead of the container default `/data/grugthink_config.yaml`.

Secrets (Discord tokens, LLM/API keys, Sentry DSN) are supplied at runtime via config/env or the dashboard - never hardcode them in source. If you fork a personality, keep it in `personalities/`.

## LLM engine (v2: spark-gateway native)

Chat and embeddings run against the owned, in-cluster **spark-gateway** (OpenAI-compatible) via `src/grugthink/llm.py` - no `torch`/`sentence-transformers`. Configure with:

- `SPARK_GATEWAY_URL` (or `GRUGTHINK_LLM_URL` / `OLLAMA_URLS`) - the gateway base URL, e.g. `http://spark-gateway.spark-gateway.svc:8080`.
- `GRUGTHINK_LLM_MODEL` - chat model (default `poolside/Laguna-S-2.1-NVFP4`).
- `GRUGTHINK_EMBED_MODEL` - embedding model (default `nomic-embed-text:v1.5`).

### Chat reply fallback ladder

Discord chat replies walk `backend_ladder()` in `src/grugthink/bot/llm_clients.py` in order, engaging later tiers only when earlier tiers return no usable reply:

1. **Ollama** (`OLLAMA_URLS`) - always-tried-first primary via `spark-gateway` or local Ollama.
2. **Poolside** (`POOLSIDE_API_KEY`) - single-shot fallback tier 1.
3. **OpenRouter** (`OPENROUTER_API_KEY`) - single-shot fallback tier 2.
4. **Gemini** (`GEMINI_API_KEY` / `USE_GEMINI`) - final fallback tier when `GEMINI_API_KEY` is configured (`USE_GEMINI` is derived from it).

Leaving the fallback keys unset keeps the bot fully on the primary gateway. If all configured backends are unreachable, chat degrades to a canned in-character line and memory falls back to keyword search - it never crashes the bot.

## Status

Imported into the monorepo as a curated, public-safe snapshot (deployment/infra
tooling and internal dev notes were intentionally left out of the import). See
the repo root for the code-review side of Grug.
