#!/bin/sh
# Run npm in a container, so Node.js doesn't have to be installed. Example: ./node.sh npm run build
# It uses the network of the computer, because containers can't always reach the internet.
cd "$(dirname "$0")" || exit 1
exec docker run --rm --network host --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -e ASTRO_TELEMETRY_DISABLED=1 -v "$PWD:/site" -w /site \
  node:24-alpine@sha256:deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f "$@"
