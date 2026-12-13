#!/usr/bin/env bash
# Public-edge health probe for the post-deploy synthetic (#499).
#
# usage: edge_probe.sh <url>
#
# Requires an explicit 200 (a 3xx must not pass: /livez can 307 on FastAPI
# trailing-slash with the CF worker's redirect:manual, Qodo review on #526).
# Short retries absorb tunnel/cache wobble; a genuinely-down edge exhausts
# them.
#
# Exit codes:
#   0  the URL answered 200
#   1  it never did: the deploy is suspect and the caller rolls back
#   3  every answer was a 403 that Cloudflare itself generated (a WAF or
#      security rule blocked the probe). That is an edge policy decision about
#      where the runner sits, not a fact about this deploy. On 2026-12-07 the
#      api origin's zone blocked the Worker subrequest by country whenever the
#      hosted runner reached Cloudflare outside the US, and three healthy
#      deploys rolled back. The caller warns and does not roll back.
#
# A 403 counts as Cloudflare-generated only when its body carries
# Cloudflare's own error markers. The apps never emit them: /livez and
# /readyz are exempt from cf_auth, and cf_auth answers 401 with JSON.
set -uo pipefail

url=${1:?usage: edge_probe.sh <url>}
attempts=${EDGE_PROBE_ATTEMPTS:-5}
delay=${EDGE_PROBE_DELAY:-6}

body=$(mktemp)
trap 'rm -f "$body"' EXIT

cf_block() {  # cf_block <body-file>: a Cloudflare-generated block response
  grep -Eq '"cloudflare_error"[[:space:]]*:[[:space:]]*true|error code: 10[0-9][0-9]|Cloudflare Ray ID|you have been blocked' "$1"
}

code=000
blocked_only=true
for i in $(seq 1 "$attempts"); do
  : > "$body"
  code=$(curl -s -o "$body" -w '%{http_code}' -H 'Accept: application/json' \
    --connect-timeout 5 -m 12 "$url" 2>/dev/null) || true
  code=${code:0:3}
  [ -n "$code" ] || code=000
  [ "$code" = "200" ] && exit 0
  if [ "$code" != "403" ] || ! cf_block "$body"; then
    blocked_only=false
  fi
  [ "$i" -lt "$attempts" ] && sleep "$delay"
done

echo "  last status for $url: $code"
if [ "$blocked_only" = "true" ]; then
  echo "  Cloudflare blocked every probe of $url (edge security rule, not the app): $(head -c 160 "$body" | tr -d '\n')"
  exit 3
fi
exit 1
