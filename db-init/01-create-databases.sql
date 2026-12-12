-- Runs only the first time the postgres data volume is initialised.
-- Database-per-service: the order-service owns its own logical database.
CREATE DATABASE orders;
