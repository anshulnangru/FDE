-- Restore Wide World Importers (MIT, microsoft/sql-server-samples) once; safe to re-run.
SET NOCOUNT ON;
IF DB_ID('WideWorldImporters') IS NULL
BEGIN
    PRINT 'Restoring WideWorldImporters...';
    RESTORE DATABASE WideWorldImporters
        FROM DISK = '/var/opt/mssql/backup/WideWorldImporters-Full.bak'
        WITH MOVE 'WWI_Primary'         TO '/var/opt/mssql/data/WideWorldImporters.mdf',
             MOVE 'WWI_UserData'        TO '/var/opt/mssql/data/WideWorldImporters_UserData.ndf',
             MOVE 'WWI_Log'             TO '/var/opt/mssql/data/WideWorldImporters.ldf',
             MOVE 'WWI_InMemory_Data_1' TO '/var/opt/mssql/data/WideWorldImporters_InMemory_Data_1',
             RECOVERY;
END
ELSE PRINT 'WideWorldImporters already restored.';
GO

-- Row counts for the P2P tables we use (M0 acceptance: printed and recorded).
USE WideWorldImporters;
SELECT 'Purchasing.Suppliers' AS tbl, COUNT(*) AS n FROM Purchasing.Suppliers
UNION ALL SELECT 'Purchasing.PurchaseOrders', COUNT(*) FROM Purchasing.PurchaseOrders
UNION ALL SELECT 'Purchasing.PurchaseOrderLines', COUNT(*) FROM Purchasing.PurchaseOrderLines
UNION ALL SELECT 'Purchasing.SupplierTransactions', COUNT(*) FROM Purchasing.SupplierTransactions
UNION ALL SELECT 'Warehouse.StockItems', COUNT(*) FROM Warehouse.StockItems;
GO
