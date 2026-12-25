#!/bin/sh
# Pull the latest image and replace the running container. Run as root on the
# instance. The deploy workflow sends this file through AWS Systems Manager on
# every push to main; it can also be run by hand.
#
# Expects /app/assistant/.env (see .env.example). Keeps state in
# /app/assistant/data. Its output appears in the public workflow log, so it
# prints the container's status only, never the bot's own logs.
set -eu

IMAGE=ghcr.io/msmania/true-assistant:latest
NAME=assistant
DIR=/app/assistant

docker pull -q "$IMAGE"
docker rm -f "$NAME" >/dev/null 2>&1 || true

mkdir -p "$DIR/data"
chown 1000:1000 "$DIR/data"

# The build stamps the image with its commit; pass it on so the bot knows
# which version it is running.
VERSION=$(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$IMAGE")

docker run -d --name "$NAME" --restart unless-stopped \
  -e "ASSISTANT_VERSION=$VERSION" \
  --env-file "$DIR/.env" \
  -v "$DIR/data:/data" \
  "$IMAGE" >/dev/null

docker image prune -f >/dev/null

# Fail the deploy if the container died right after starting.
sleep 10
state=$(docker inspect -f '{{.State.Status}}' "$NAME")
echo "container $NAME: $state, version $VERSION"
[ "$state" = running ]
