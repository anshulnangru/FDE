-- Runs once on first Postgres start. Tables, roles and RLS: scripts/app_schema.sql (applied by load_reference).
CREATE EXTENSION IF NOT EXISTS vector;
