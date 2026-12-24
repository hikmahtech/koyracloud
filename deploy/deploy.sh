#!/usr/bin/env bash
# Build + load the control-plane image onto the manager and deploy the stack.
# Instance config lives in deploy/koyracloud.env (gitignored). Prereqs and the
# eight Docker secrets are described in deploy/README.md.
#
#   deploy.sh                  build this checkout and deploy it. Stops if the live
#                              control plane may be a release (its name has a slash)
#   deploy.sh --settings-only  apply koyracloud.env, keep the live image, build nothing
#   deploy.sh --build          build this checkout, whatever is live
set -euo pipefail
MODE=${1:-}
case "$MODE" in ""|--settings-only|--build) ;; *) echo "unknown option: $MODE" >&2; exit 2 ;; esac
cd "$(dirname "$0")/.."

ENV_FILE=${KOYRA_ENV_FILE:-deploy/koyracloud.env}
if [ -f "$ENV_FILE" ]; then
  set -a; . "$ENV_FILE"; set +a
else
  echo "warning: $ENV_FILE not found — relying on the current environment" >&2
fi

# Fail fast on config that deploys fine but never schedules/routes: an empty
# KOYRA_CONTROL_NODE renders the constraint `node.hostname ==` (matches no
# node, service silently stays 0/1); an empty KOYRA_HOST renders an invalid
# Traefik rule Host(``).
: "${KOYRA_CONTROL_NODE:?set KOYRA_CONTROL_NODE in $ENV_FILE — a manager hostname (docker node ls)}"
: "${KOYRA_HOST:?set KOYRA_HOST in $ENV_FILE — the control-plane hostname}"

# Your swarm's docker context (see `docker context ls`); falls back to the
# current/active context.
CTX=${DOCKER_CONTEXT:-default}
IMAGE=${KOYRA_IMAGE:-koyracloud:local}

# Only "no such service" means a fresh install. Any other error must not look like one.
if ! LIVE=$(docker --context "$CTX" service inspect koyracloud_control-plane \
    --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' 2>&1); then
  case "$LIVE" in
    *[Nn]"o such service"*) LIVE= ;;
    *) echo "error: cannot see what is live on '$CTX': $LIVE" >&2; exit 1 ;;
  esac
fi
LIVE=${LIVE##*$'\n'}      # docker may print a warning first
[ -z "$LIVE" ] || echo "==> live now: $LIVE"

if [ "$MODE" = --settings-only ]; then
  [ -n "$LIVE" ] || { echo "error: no control plane is live on '$CTX' yet" >&2; exit 1; }
  # A move needs more than settings: the database, and perhaps the image, exist on
  # the old node only.
  PINS=$(docker --context "$CTX" service inspect koyracloud_control-plane \
    --format '{{range .Spec.TaskTemplate.Placement.Constraints}}{{println .}}{{end}}')
  case "$PINS" in
    *"node.hostname == "*)
      grep -qxF "node.hostname == $KOYRA_CONTROL_NODE" <<<"$PINS" || {
        echo "error: KOYRA_CONTROL_NODE is '$KOYRA_CONTROL_NODE', but the control plane runs elsewhere:" >&2
        echo "$PINS" >&2
        echo "Move its data first (docs/DISASTER-RECOVERY.md), then use --build" >&2
        exit 1
      } ;;
  esac
  IMAGE=$LIVE
elif [ "$MODE" != --build ] && [ -n "$LIVE" ] \
    && { [ "$LIVE" != "$IMAGE" ] || [[ "$LIVE" == */* ]]; }; then
  # A name with a slash can be a release that CI built. Do not replace it with
  # whatever this checkout holds, unless asked to.
  echo "error: the live control plane may be a release: $LIVE. Choose one:" >&2
  echo "  DOCKER_CONTEXT=$CTX $0 --settings-only   keeps it and applies your settings" >&2
  echo "  DOCKER_CONTEXT=$CTX $0 --build           replaces it with a build of this checkout" >&2
  exit 1
fi

if [ "$MODE" != --settings-only ]; then
# The image is loaded on one node only, so the control plane must run on that one.
NODE=$(docker --context "$CTX" info --format '{{.Name}}')
if [ "$NODE" != "$KOYRA_CONTROL_NODE" ]; then
  echo "error: docker context '$CTX' is node '$NODE', but KOYRA_CONTROL_NODE is" \
    "'$KOYRA_CONTROL_NODE'. The control plane could not find its image there." >&2
  exit 1
fi
echo "==> building $IMAGE locally"
# KOYRA_GA_MEASUREMENT_ID (from koyracloud.env, optional) is baked into the SPA at
# build time; empty => no analytics tag.
docker build -f control-plane/Dockerfile -t "$IMAGE" \
  --build-arg KOYRA_GA_MEASUREMENT_ID="${KOYRA_GA_MEASUREMENT_ID:-}" .

echo "==> loading $IMAGE onto $CTX"
docker save "$IMAGE" | docker --context "$CTX" load
fi

echo "==> deploying stack"
export KOYRA_IMAGE="$IMAGE"
# The same default as in runtime-image.sh, so both use one name.
export KOYRA_RUNTIME_IMAGE="${KOYRA_RUNTIME_IMAGE:-${KOYRA_REGISTRY:-127.0.0.1:5000}/koyracloud-runtime:latest}"
# DB dir default: the legacy NFS path, so installs that predate KOYRA_DB_DIR
# keep their DB. Set KOYRA_DB_DIR (koyracloud.env) to a local path on the
# control node — SQLite WAL is unsupported on NFS (#67).
export KOYRA_DB_DIR="${KOYRA_DB_DIR:-${KOYRA_NFS_BASE:-/mnt/koyracloud}/cp}"
# Base stack + opt-in overlays: NFS-backed registry/redis volumes when an NFS
# server is configured (multi-node), and the `monitoring` network join for
# swarms that run the Prometheus overlay (see the files for details).
STACK_FILES=(-c deploy/koyracloud-stack.yml)
if [ -n "${KOYRA_NFS_SERVER:-}" ]; then
  STACK_FILES+=(-c deploy/koyracloud-nfs.yml)
fi
# Must come AFTER the NFS overlay: it takes Redis back off NFS onto a host path
# and pins it, and the later -c file wins. See the file for why an AOF on NFS
# wedges the queue into MISCONF.
if [ -n "${KOYRA_REDIS_DIR:-}" ]; then
  # Absolute or nothing: Docker reads a non-absolute bind source as a NAMED
  # VOLUME, so a typo here would deploy cleanly and quietly keep the AOF in a
  # volume rather than on the disk you meant.
  case "$KOYRA_REDIS_DIR" in
    /*) ;;
    *) echo "error: KOYRA_REDIS_DIR must be an absolute path (got '$KOYRA_REDIS_DIR')" >&2; exit 1 ;;
  esac
  STACK_FILES+=(-c deploy/koyracloud-redis-local.yml)
fi
if [ "${KOYRA_MONITORING:-}" = "1" ]; then
  STACK_FILES+=(-c deploy/koyracloud-monitoring.yml)
fi
if [ "${KOYRA_WILDCARD_CERT:-}" = "1" ]; then
  STACK_FILES+=(-c deploy/koyracloud-wildcard-cert.yml)
fi
docker --context "$CTX" stack deploy --with-registry-auth --resolve-image=never \
  "${STACK_FILES[@]}" koyracloud
# Same image tag + unchanged spec won't recreate the task, so force a roll to
# pick up the rebuilt image.
docker --context "$CTX" service update --force koyracloud_control-plane >/dev/null

# Here and not only in install.sh, so an update of koyracloud also updates the
# base image of the apps. An app gets it on its next deploy.
[ "$MODE" = --settings-only ] || bash deploy/runtime-image.sh || echo "warning: the control plane is deployed, but the base image" \
  "of the apps was not updated (see above). Run deploy/runtime-image.sh again" >&2

echo "==> done. service:"
docker --context "$CTX" service ls --filter name=koyracloud
