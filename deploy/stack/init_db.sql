-- Runs once, as the Postgres superuser, when the stack's database is created.
--
-- The application connects as claimsrag_app: not a superuser and without
-- BYPASSRLS, so the tenant row-level-security policies apply to it (a
-- superuser skips them, and the app logs a warning when it detects that).
-- It owns the database and runs the Alembic migrations itself.
--
-- CREATE EXTENSION needs a superuser, so it happens here; the migration's
-- own "CREATE EXTENSION IF NOT EXISTS vector" then finds it in place.
CREATE ROLE claimsrag_app LOGIN PASSWORD 'stack-test-db-password' NOSUPERUSER NOBYPASSRLS;
ALTER DATABASE claimsrag OWNER TO claimsrag_app;
CREATE EXTENSION IF NOT EXISTS vector;
