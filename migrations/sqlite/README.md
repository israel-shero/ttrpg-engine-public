# SQLite schema version 3

Opening a repository initializes a new database or upgrades the unversioned
prototype layout under a write lock. The versioned DDL is embedded in the
adapter so an installed package can initialize without a repository checkout.
Version 1 preserves the old receipts table as historical data. Its rolls do
not become authoritative intents, events, or consumable receipts. Do not run
the prototype writer against the upgraded file.

Use SQLiteRepository.backup to create a consistent backup in a new file.
Open that copy with SQLiteRepository to inspect or restore it. Exercise
upgrades and restores on synthetic fixtures until a live migration is approved.

The adapter is a trusted persistence interface. In one transaction, the
command service must authorize the caller, reserve the command, and return a
cached result if it exists. Otherwise, it resolves the action and commits the
receipt, event, and response before returning anything. If resolution fails,
let the exception leave the transaction so the reservation rolls back too.

Version 2 adds action grants. Version 3 allows a null event receipt. Every
event references its intent directly, and a non-null receipt still has to
match the same campaign and request. SQLite repository connections enable
foreign keys and recursive triggers, including delete protection for REPLACE.
Direct file or schema access is trusted.

The dedicated initialization connection disables foreign-key enforcement
before taking `BEGIN IMMEDIATE` so it can replace a referenced table. It
reads the application and version markers **under the lock**. A v1 upgrade
first creates the grant table. Both v1 and v2 rebuild only events, retaining
history, dependent tables, indexes and triggers. The adapter installs
append-only guards and requires an empty `PRAGMA foreign_key_check` before
stamping v3. One commit covers all changes. Failure leaves the original
version available for retry. Opening a current file performs no DDL.
