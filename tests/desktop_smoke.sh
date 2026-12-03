#!/usr/bin/env bash
# Every invocation creates its own project; never target the user's operational volume.
set -eu
cd "$(dirname "$0")/.."
p="sophia-test-$(python3 -c 'import uuid; print(uuid.uuid4().hex[:16])')"
f=$(mktemp); export SOPHIA_FIXTURES="$PWD/tests"
# Distinct ephemeral loopback port; service can only reach others on this isolated network.
printf '%s\n' 'services:' '  desk:' '    command: [python,-m,uvicorn,desktop_replay:app,--app-dir,/checks,--host,0.0.0.0,--port,"8000",--no-access-log]' '    ports: !override ["127.0.0.1::8000"]' '    volumes: ["${SOPHIA_FIXTURES}:/checks:ro"]' 'networks:' '  default:' '    internal: true' > "$f"
c=(docker compose -p "$p" -f windows/compose.yaml -f "$f")
cleanup(){ "${c[@]}" down -v >/dev/null; rm -f "$f"; }
trap cleanup EXIT
"${c[@]}" up -d --no-build --wait --wait-timeout 80 desk
"${c[@]}" exec -T desk python /checks/desktop_check.py fresh
"${c[@]}" up -d --force-recreate --no-build --wait --wait-timeout 80 desk
"${c[@]}" exec -T desk python /checks/desktop_check.py resumed
