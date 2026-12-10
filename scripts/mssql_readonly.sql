-- Read-only login for the optional live ERP adapter (src/reference/erp_wwi.py). Run once as sa:
--   docker compose --profile erp exec mssql /opt/mssql-tools18/bin/sqlcmd -C -U sa -P "$MSSQL_SA_PASSWORD" \
--     -v RO_PASSWORD="$MSSQL_RO_PASSWORD" -i /dev/stdin < scripts/mssql_readonly.sql
IF NOT EXISTS (SELECT 1 FROM sys.server_principals WHERE name = 'assurance_ro')
    CREATE LOGIN assurance_ro WITH PASSWORD = '$(RO_PASSWORD)', CHECK_POLICY = ON;
GO
USE WideWorldImporters;
IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = 'assurance_ro')
    CREATE USER assurance_ro FOR LOGIN assurance_ro;
ALTER ROLE db_datareader ADD MEMBER assurance_ro;   -- SELECT only: no insert/update/delete/DDL
GO
