#!/usr/bin/env bash
# Build the base buildpack image (the FROM of generated app images) and push it
# into the instance registry. Each app gets a changed image on its next deploy.
#
#   bash deploy/runtime-image.sh              after an update of koyracloud
#   bash deploy/runtime-image.sh --no-cache   for the newest Node and OS packages
#
# Python comes from the pinned digest in runtime-image/Dockerfile.
#
# The push matters: no running container uses this image, so a local copy is
# deleted by any `docker system prune` and every manifest build then fails with
# "pull access denied" (#66). `docker build` pulls it again from the registry.
set -euo pipefail
cd "$(dirname "$0")/.."

ENV_FILE=${KOYRA_ENV_FILE:-deploy/koyracloud.env}
if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi
CTX=${DOCKER_CONTEXT:-default}
REGISTRY=${KOYRA_REGISTRY:-127.0.0.1:5000}
RUNTIME=${KOYRA_RUNTIME_IMAGE:-$REGISTRY/koyracloud-runtime:latest}

case "$RUNTIME" in
  "$REGISTRY"/*) push=1 ;;
  *) push=0
     if docker --context "$CTX" image inspect "$RUNTIME" >/dev/null 2>&1 \
         || docker --context "$CTX" pull -q "$RUNTIME" >/dev/null 2>&1; then
       echo "==> kept the base image $RUNTIME: it is not in the instance registry, so you manage it"
       exit 0
     fi ;;
esac

echo "==> building the base image $RUNTIME"
# No attestation: it holds the build time, so an unchanged image would get a new
# id and every app would build again.
BUILDX_NO_DEFAULT_ATTESTATIONS=1 docker build "$@" -f runtime-image/Dockerfile -t "$RUNTIME" runtime-image/
if [ "$CTX" != default ]; then
  docker save "$RUNTIME" | docker --context "$CTX" load
fi

if [ "$push" = 0 ]; then
  echo "warning: $RUNTIME is only on this node, so an image prune deletes it. Push it yourself," \
    "or unset KOYRA_RUNTIME_IMAGE to use the instance registry" >&2
  exit 0
fi
echo "==> pushing it to the instance registry"
for _ in $(seq 1 30); do
  err=$(docker --context "$CTX" push "$RUNTIME" 2>&1 >/dev/null) && exit 0
  sleep 2
done
echo "error: could not push $RUNTIME: $err" >&2
exit 1
