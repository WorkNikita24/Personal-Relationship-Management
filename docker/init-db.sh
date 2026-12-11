#!/bin/sh
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -v app_password="$POSTGRES_PASSWORD" <<'SQL'
CREATE ROLE pcintel LOGIN PASSWORD :'app_password' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
ALTER DATABASE pcintel OWNER TO pcintel;
GRANT ALL ON SCHEMA public TO pcintel;
SQL
