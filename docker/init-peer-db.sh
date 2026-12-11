#!/bin/sh
set -eu
psql -v ON_ERROR_STOP=1 --username postgres --dbname pcintel <<'SQL'
CREATE ROLE pcintel LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
ALTER DATABASE pcintel OWNER TO pcintel;
GRANT ALL ON SCHEMA public TO pcintel;
SQL
# Persist the restrictive policy as well as using the explicit server HBA path.
# The entrypoint's passwordless-init trust stanza must not become a latent TCP
# policy if this fresh volume is later started with another command.
cp /etc/postgresql/pg_hba.launch.conf "$PGDATA/pg_hba.conf"
