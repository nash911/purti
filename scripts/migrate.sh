#!/usr/bin/env bash
# Bring an existing database up to date by applying every migration in order.
# For a new database, run db/schema.sql instead. The migrations are safe to run more than once.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${DATABASE_URL:?Set DATABASE_URL to the Postgres connection string}"

for file in db/migrations/*.sql; do
  echo "Applying $file"
  psql "$DATABASE_URL" --no-psqlrc --quiet --single-transaction -v ON_ERROR_STOP=1 -f "$file"
done
echo "All migrations applied"
