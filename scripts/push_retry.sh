#!/usr/bin/env bash
# Push one image, retrying ONCE when the registry answers a 5xx (#2076).
#
# usage: push_retry.sh <image-ref>
#
# deploy.k8s for a93780f failed at 23:07Z on 2026-12-09 with `received
# unexpected HTTP status: 500 Internal Server Error` on the push; the 23:19Z
# runs passed. A 500 there is the registry's storage failing the final blob
# rename, which clears by itself, so one push after a short wait usually lands.
#
# Only a 5xx status is retried, and only once. Any other failure
# (unauthorized, denied, a 4xx, a missing local image) fails at once, and a
# second 5xx fails the step. The login happened earlier, so no credential is
# on this command line; the script prints only docker's own output and the
# image ref.
set -uo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: $0 <image-ref>" >&2
  exit 2
fi
ref=$1
delay=${PUSH_RETRY_DELAY:-15}
server_error='received unexpected HTTP status: 5[0-9][0-9]'

err=$(mktemp "${TMPDIR:-/tmp}/push_retry.XXXXXX")
child=""
trap 'rm -f "$err"' EXIT
# A cancelled job sends TERM. Bash runs a trap only once its foreground
# command returns, so docker runs in the background and is waited on: the
# signal then stops the push and exits, and the exit runs the cleanup above.
# shellcheck disable=SC2329  # invoked from the traps below
on_signal() {
  [ -n "$child" ] && kill -TERM "$child" 2>/dev/null
  exit "$1"
}
trap 'on_signal 130' INT
trap 'on_signal 143' TERM

push() {
  docker push "$ref" 2> "$err" &
  child=$!
  wait "$child"
  local rc=$?
  child=""
  cat "$err" >&2
  return "$rc"
}

push && exit 0
rc=$?
if ! grep -Eq "$server_error" "$err"; then
  exit "$rc"
fi
echo "push_retry: registry answered a 5xx for $ref (exit $rc), retrying once in ${delay}s" >&2
sleep "$delay"
push
exit $?
