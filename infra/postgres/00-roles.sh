set -eu

export FORGE_MIGRATOR_PASSWORD="$(cat /run/secrets/migration_password)"
export FORGE_APP_PASSWORD="$(cat /run/secrets/app_password)"

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    --set ON_ERROR_STOP=1 <<'SQL'
\getenv migration_password FORGE_MIGRATOR_PASSWORD
\getenv app_password FORGE_APP_PASSWORD
\getenv database_name POSTGRES_DB

CREATE ROLE forge_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    PASSWORD :'migration_password';
CREATE ROLE forge_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    PASSWORD :'app_password';

ALTER DATABASE :"database_name" OWNER TO forge_migrator;
REVOKE ALL ON DATABASE :"database_name" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"database_name" TO forge_migrator, forge_app;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA forge AUTHORIZATION forge_migrator;
GRANT USAGE ON SCHEMA forge TO forge_app;
SQL

unset FORGE_MIGRATOR_PASSWORD FORGE_APP_PASSWORD
