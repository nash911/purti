#!/usr/bin/env bash
# Check that db/schema.sql creates the same database as running every migration.
# Uses a temporary Postgres container.
set -euo pipefail
cd "$(dirname "$0")/.."

container="purti-schema-check-$$"
work=$(mktemp -d)
trap 'docker rm -f "$container" >/dev/null 2>&1; rm -rf "$work"' EXIT

docker run -d --name "$container" -e POSTGRES_PASSWORD=check postgres:17-alpine >/dev/null
for _ in $(seq 60); do
  # -h: the image's setup phase listens only on the local socket, so this waits for the real start.
  docker exec "$container" pg_isready -q -h 127.0.0.1 -U postgres && break
  sleep 0.5
done

run_sql() { # database, then SQL on stdin
  docker exec -i "$container" psql -U postgres -d "$1" -q -v ON_ERROR_STOP=1 --single-transaction
}
quietly() { # show output only if the command fails
  "$@" >"$work/log" 2>&1 || { cat "$work/log" >&2; exit 1; }
}
dump() {
  docker exec "$container" pg_dump -U postgres --inserts "$1" |
    grep -vE '^(\\(un)?restrict |--|$)' |
    sed -E "s/'[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:.]+\+00'/'<time>'/g; /INSERT INTO public.family_contacts/s/'[0-9a-f-]{36}'/'<id>'/"
}

# Roles and publication that every Supabase project already has.
echo "create role anon nologin; create role service_role nologin bypassrls;" | run_sql postgres
for db in from_schema from_migrations; do
  docker exec "$container" createdb -U postgres "$db"
  echo "create publication supabase_realtime;" | quietly run_sql "$db"
done

quietly docker exec -i "$container" psql -U postgres -d from_schema -v ON_ERROR_STOP=1 <db/schema.sql
for file in db/migrations/*.sql; do
  quietly run_sql from_migrations <"$file"
done

dump from_schema >"$work/schema.sql"
dump from_migrations >"$work/migrations.sql"
if ! diff -u "$work/migrations.sql" "$work/schema.sql"; then
  echo "db/schema.sql does not match the migrations (- migrations, + schema.sql)" >&2
  exit 1
fi
echo "db/schema.sql matches the migrations ($(grep -c '^CREATE TABLE' "$work/schema.sql") tables)"
