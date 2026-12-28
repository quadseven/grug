#!/usr/bin/env bash
# Build one service image from services/Dockerfile, with this week's stored
# layers when the image-layers action restored them.
#
# usage: build_service_image.sh <webhook|api> <image-ref> <commit-sha>
#        build_service_image.sh <webhook|api> --store
#
# The first form loads the image into the runner's docker. --store builds the
# `runtime` stage only and writes its layers to .image-layers/<service>, for
# image-layers.yml.
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "usage: $0 <webhook|api> (<image-ref> <commit-sha> | --store)" >&2
  exit 2
fi
svc=$1
layers=".image-layers/$svc"
args=(services -f services/Dockerfile --build-arg "SERVICE=$svc")
if [ -f "$layers/index.json" ]; then
  args+=(--cache-from "type=local,src=$layers")
else
  echo "build_service_image: no stored layers for $svc, building all of them"
fi

if [ "$2" = "--store" ]; then
  docker buildx build "${args[@]}" --target runtime \
    --cache-to "type=local,dest=$layers.new" --output type=cacheonly
  # The old folder would keep every layer it ever held.
  rm -rf "$layers"
  mv "$layers.new" "$layers"
  exit 0
fi

ref=$2
sha=${3:?commit sha required}
docker buildx build "${args[@]}" --load -t "$ref" \
  --build-arg DD_GIT_REPOSITORY_URL="github.com/${GITHUB_REPOSITORY:?}" \
  --build-arg DD_GIT_COMMIT_SHA="$sha"
# Two versions share a layer exactly when it has the same line here.
echo "layers of $svc:"
docker image inspect --format '{{range .RootFS.Layers}}{{println .}}{{end}}' "$ref"
