#!/usr/bin/env bash
# Local helper for running the forwarder by hand (same as the GitHub Action).
#   ./forward.sh              normal sync
#   ./forward.sh --test-eitaa read the Eitaa channel and list its posts
#   ./forward.sh --preview    show the posts that would be sent
#   ./forward.sh --send-latest 1
set -euo pipefail
cd "$(dirname "$0")"
exec python3 -m eitaa2bale --config config.json "$@"
