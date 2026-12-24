#!/usr/bin/env bash
# Build the base buildpack image (the FROM of generated app images) and push it
# into the instance registry. Run it again to give the apps a newer Python, Node
# or OS: each app gets it on its next deploy.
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

echo "==> building the base image $RUNTIME"
docker build --pull -f runtime-image/Dockerfile -t "$RUNTIME" runtime-image/
if [ "$CTX" != default ]; then
  docker save "$RUNTIME" | docker --context "$CTX" load
fi

case "$RUNTIME" in
  "$REGISTRY"/*)
    echo "==> pushing it to the instance registry"
    for i in $(seq 1 30); do
      docker --context "$CTX" push "$RUNTIME" >/dev/null 2>&1 && exit 0
      sleep 2
    done
    echo "error: the registry does not answer. Run deploy/runtime-image.sh again later:" \
         "apps keep the old base image until then" >&2
    exit 1 ;;
  *) echo "warning: $RUNTIME is not in the instance registry. Push it there yourself, or it is" \
          "lost with the next image prune" >&2 ;;
esac
