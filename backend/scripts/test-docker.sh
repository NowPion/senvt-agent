#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
project="senvt-test-$(openssl rand -hex 6)"
export POSTGRES_PASSWORD="$(openssl rand -hex 24)"
compose=(docker compose -f "$PWD/deploy/test.yml" -p "$project")
trap '"${compose[@]}" down' EXIT
"${compose[@]}" up -d --wait --wait-timeout 30
address=$("${compose[@]}" port database 5432)
export TEST_DATABASE_URL="postgresql+asyncpg://postgres:${POSTGRES_PASSWORD}@${address}/senvt_agent_test"
# Isolate all settings from any real assets or credentials in the development environment.
export DATABASE_URL="postgresql+asyncpg://postgres:${POSTGRES_PASSWORD}@${address}/senvt_agent"
export MASTER_ENCRYPTION_KEY_B64="$(openssl rand -base64 32)"
export APPROVAL_SIGNING_KEY="$(openssl rand -hex 32)"
export WEBHOOK_TOKEN="$(openssl rand -hex 24)"
export REDIS_URL=redis://127.0.0.1:6379/15 LLM_API_KEY='' EXTERNAL_WORKER=false SENVT_BACKUP_REPLICA_DIR=''
cd backend
uv run --frozen pytest -q "$@"
