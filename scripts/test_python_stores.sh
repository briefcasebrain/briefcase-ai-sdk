#!/usr/bin/env bash
# Run pytest with disposable PostgreSQL, MySQL and Redis instances.
set -euo pipefail
cd "$(dirname "$0")/.."
compose=(docker compose -p "briefcase-ai-tests-$$" -f tests/budgets/compose.yaml)
trap '"${compose[@]}" down --volumes' EXIT
"${compose[@]}" up -d --wait
pg=$("${compose[@]}" port postgres 5432)
mysql=$("${compose[@]}" port mysql 3306)
redis=$("${compose[@]}" port redis 6379)
export BRIEFCASE_TEST_POSTGRES_URL="postgresql://postgres:localtest@$pg/budgets"
export BRIEFCASE_TEST_MYSQL_URL="mysql://budget:localtest@$mysql/budgets"
export BRIEFCASE_TEST_REDIS_URL="redis://$redis/0"
python -m pytest -rs "$@"
