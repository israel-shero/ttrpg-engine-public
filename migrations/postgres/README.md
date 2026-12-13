# PostgreSQL schema

Provision a dedicated schema in a disposable or approved database first.
Give the migration connection permission to create objects in that schema.
Use fresh non-autocommit connections with tuple rows. The adapter accepts a
connection factory, so the application can choose and configure a driver
without making PostgreSQL or its Python driver an offline dependency.

Version 1 creates the command, receipt, event, and cached response tables.
Version 2 adds append-only triggers on command history. Migration takes a
transaction-scoped advisory lock and commits both DDL and the schema version
together. The migration runner and DDL live in the adapter so installed
packages can initialize without a source checkout. An unsupported version
fails closed. Operators should use a backed-up, dedicated database and a
runtime role with only the permissions its service operations need.

Command transactions use READ COMMITTED. A reservation locks the campaign row
before checking for existing outcomes, so a competing request rechecks the
result after the writer commits. The revision update, receipt, event, and
result still form a single commit. Successful calls return only after commit.
The adapter does not automatically rerun transactions. On an uncertain
commit, retry the same command and request ID once the store is reachable
again. Driver failures still surface to callers.

Version 3 adds action grants. Version 4 drops the PostgreSQL event receipt `NOT NULL` constraint and
retains the conditional composite foreign key. A separate foreign key binds
every event to its reserved intent even when the receipt is null. The upgrade
uses the migration connection's transaction and advisory lock, changing the
column and schema version together. A failed or interrupted migration rolls
back to the original schema and remains repeatable. Runtime connections using
`migrate=False` require v4 and perform no DDL.

For parity tests, set TTRPG_TEST_POSTGRES_DSN to a disposable PostgreSQL
database and install psycopg in the test environment. Tests create and drop
their own isolated schemas and use independent connections. They refuse DSNs
that point to a non-local host. The default suite runs SQLite parity and skips
the PostgreSQL-only cases when no test DSN is configured.
