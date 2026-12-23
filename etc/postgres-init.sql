-- Runs once, when the database is created. The superuser loses its password first, in case the rest is interrupted.
ALTER ROLE postgres PASSWORD NULL;
\getenv password POSTGRES_PASSWORD
CREATE ROLE whaleyeah LOGIN PASSWORD :'password';
CREATE DATABASE whaleyeah OWNER whaleyeah;
