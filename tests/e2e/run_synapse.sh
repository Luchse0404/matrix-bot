#!/usr/bin/env bash
# Start a throwaway Synapse on http://localhost:8008 with test users
# bot, owner, alice, bob, eve (password "pw"). Usage: tests/e2e/run_synapse.sh [data-dir]
set -euo pipefail
DIR=$(realpath -m "${1:-/tmp/matrix-bot-e2e/synapse}")
mkdir -p "$DIR"
docker rm -f matrix-bot-e2e-synapse >/dev/null 2>&1 || true
if [ ! -f "$DIR/homeserver.yaml" ]; then
  docker run --rm -v "$DIR:/data" -e SYNAPSE_SERVER_NAME=localhost -e SYNAPSE_REPORT_STATS=no \
    matrixdotorg/synapse:latest generate
  # Bind IPv4 only (some Docker hosts lack IPv6) and relax limits that only the test
  # driver hits. Normal message/state limits stay at Synapse defaults on purpose.
  sed -i "0,/  - port: 8008/s//  - port: 8008\n    bind_addresses: ['0.0.0.0']/" "$DIR/homeserver.yaml"
  cat >> "$DIR/homeserver.yaml" <<'YAML'

rc_login:
  address: {per_second: 100, burst_count: 100}
  account: {per_second: 100, burst_count: 100}
  failed_attempts: {per_second: 100, burst_count: 100}
rc_invites:
  per_user: {per_second: 10, burst_count: 50}
YAML
fi
docker run -d --name matrix-bot-e2e-synapse -p 127.0.0.1:8008:8008 -v "$DIR:/data" \
  matrixdotorg/synapse:latest >/dev/null
until curl -sf http://localhost:8008/health >/dev/null; do sleep 1; done
for u in bot owner alice bob eve; do
  docker exec matrix-bot-e2e-synapse register_new_matrix_user -c /data/homeserver.yaml \
    -u "$u" -p pw --no-admin http://localhost:8008 >/dev/null 2>&1 || true
done
echo "Synapse ready on http://localhost:8008"
