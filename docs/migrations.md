# SQLite schema migrations

The daemon's database (`<data dir>/harness.sqlite3`) records its schema version in `PRAGMA user_version`. `Database(path)`
brings it up to date on every start, before the daemon serves anything (issue #256).

## How a database gets to the current version

1. **Version 0** (a new file, or any install from before versioning): run `SCHEMA`, `APP_SETTINGS_SCHEMA` and
   the frozen add-column list `harness/migrations/baseline.py::LEGACY_COLUMNS`, then stamp version **45**.
   This step is idempotent, so it also repairs an old install missing some legacy columns. No backup.
2. **Numbered steps**: every `harness/migrations/NNNN_<name>.py` above the current version runs in order,
   each in its own `BEGIN IMMEDIATE` ... `COMMIT` together with its `user_version` bump.
3. **Too new**: if `user_version` is higher than the newest step this code knows, the daemon refuses to start
   (`SchemaTooNewError`) without writing to the file or folding a leftover WAL into it. Upgrade the harness or restore
   a backup (`python -m harness_modules.backup.restore`, see INSTALL.md "Backups and restore").
4. **Other steps under the same numbers**: the daemon refuses to start (`SchemaMismatchError`), without writing to the
   file, as under 3, if the store lacks a table, column, index or trigger that this code's steps after 0064 up to the
   store's version add, or if it already has one that only a later step adds. The message names it. See
   [One list of steps for two repositories](#one-list-of-steps-for-two-repositories).

`python -m harness.doctor` reports the versions read-only: OK when the main store is current, WARN when it is behind (it
migrates on the next start), FAIL when any store, Stables' and the Apps' included, is too new or has other steps.

<a id="one-list-of-steps-for-two-repositories"></a>
## One list of steps for two repositories

dflippojr/agent-harness-server and this repository open each other's stores, so they share one list of steps: **a number
means the same step in both**, with the same name and the same effect on a store.

The next step:

1. Look at `harness/migrations/` on the main branch of **both** repositories, and at their open pull requests. The next
   number is one above the highest you find.
2. If the other repository has a step that this one lacks, carry that one over first, with its number and name.
3. Add your step here and open the same change in the other repository. Release neither without the other: until both
   have it, a store that took the step is refused by the side without it.
4. In that change, copy your step unchanged into the other repository's `tests/fixtures/agent_harness_steps/`. Its tests
   compare the copies with its own steps: number, name and effect.

A released step is never edited in a way that changes a store. If two steps get the same number all the same, the check
at the start (point 4 of the list above) refuses the store here. That check compares the names of tables, columns,
indexes and triggers. It can't see a different type, default or index definition under the same name, nor a step that
changes only rows, nor that a step which only removes something was not taken: if a number drops an index here and adds a
column there, their store opens here. No released step only removes something.

### A store that is refused for its steps

The store keeps every byte. If a daemon that was killed left a `-wal` file beside it, that stays too, and at most a
`-shm` file is added. `python -m harness.doctor` names every such store. The start opens the main store, Stables' store
and the store of each App with sessions, and the daemon stops at the first of these that it refuses. The store of an App
without sessions does not stop it: that one is refused when the App is first used. Start the harness that wrote the
store, or restore a backup from before that harness opened it. If the store is Stables' or an App's, the main store may
already have taken this version's steps before the daemon stopped; its `pre-migration` snapshot leads back.

- **`already has column approvals.used_at`, at v66, v67 or v68**: the first step 0066 of agent-harness-server added this
  column, which comes with step 0069 here. Start a current agent-harness-server on the data: its step 0069 brings such a
  store up to date, and from then on it opens here too. Its start does not open the store of an App without sessions
  either, so run the doctor of this repository again afterwards. A store that it still names needs its App used once on
  agent-harness-server. All this also holds for a store that an earlier version of this repository left at v68 with
  `duplicate column name: used_at`.
- **Any other name**: the two repositories gave one number to two steps. Neither can open the other's store until one of
  the steps gets a new number.

The one exception is an App's store that still needs the one-time move of its files ([Per-App stores](#per-app-stores)):
the files are moved, and such a WAL is folded in, before the store is refused. Nothing is lost, and the harness with the
right steps finishes the move.

## Adding a schema migration

- Add a new file `harness/migrations/NNNN_<short_name>.py`: four digits, the next number after the highest
  existing one in this repository and in agent-harness-server
  ([why](#one-list-of-steps-for-two-repositories); the first is `0046`), lowercase name. Numbers must be gap-free and
  unique; the loader fails fast on duplicates, gaps, or a module without `up`, so CI catches two PRs here that picked
  the same number. If another PR merged first with your number, renumber yours.
- Expose one function:

  ```python
  def up(conn: sqlite3.Connection) -> None:
      conn.execute("ALTER TABLE sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
  ```

- Use `conn.execute` only. Never `executescript` (it commits implicitly, breaking the step's transaction)
  and never `BEGIN`/`COMMIT`/`ROLLBACK`: the runner owns the transaction.
- **Do not edit `SCHEMA` or `baseline.py`.** A fresh database is bootstrapped to version 45 and then runs the
  same numbered steps as an upgraded one, so both end with the same schema. Add new tables in a migration
  too (`CREATE TABLE ...`), not in `SCHEMA`.
- If the change needs a value in a JSON column, add the column name to `JSON_COLUMNS` in `harness/db.py` as
  before.
- Test it: open a database built at the previous version with `Database(path)` and compare against a fresh
  one (`tests/test_migrations.py` has the helpers; `Database(path, migrations=[(46, up), ...])` runs an
  explicit step list).

### Rebuilding a table

SQLite can't drop constraints, change a column type, or (portably) rename/drop columns in place. Rebuild:

```python
def up(conn):
    conn.execute("CREATE TABLE jobs_new (id TEXT PRIMARY KEY, name TEXT NOT NULL, ...)")
    conn.execute("INSERT INTO jobs_new (id, name, ...) SELECT id, name, ... FROM jobs")
    conn.execute("DROP TABLE jobs")
    conn.execute("ALTER TABLE jobs_new RENAME TO jobs")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_name ON jobs(name)")  # recreate the table's indexes
```

Recreate every index and trigger the old table had; they are dropped with it.

## Backups and rollback

Before the first pending step on an existing database, the runner writes a verified copy to
`<data dir>/pre-migration/harness-v<from>-<YYYYmmddTHHMMSS>.sqlite3`. That includes a pre-versioning file
(version 0) that already held tables: it is bootstrapped to 45 first (add-only), then backed up as v45 before
any numbered step. Only a fresh, empty database gets no backup. These files are never deleted automatically.

A step that rewrites stored values can expose a callable `StorageRewrite(migrate, sanitize_backup, finish)` in place
of `up`. The runner applies `sanitize_backup` to an in-memory copy before writing the snapshot, then compacts that
copy. The snapshot retains its original schema version, so its transformed values must still suit that version.
`finish` runs after the step commits and on later opens: it must track unfinished work durably and return quickly
once done. A cleanup failure prevents startup; the next open retries it before any further migration or request.

Step 0067 keeps existing approval links working in the live database. Its pre-migration snapshot has empty link
fields, which both the older and newer schemas understand as unissued links; restoring it keeps the approvals
pending, with owner decisions still available, and permits new links to be issued after upgrading. The live
database is compacted and its WAL truncated before startup completes, with a durable marker for cleanup retries,
whether or not any approval still has a link (a deleted link can remain in freed pages). The same cleanup empties the
link fields in every older `.sqlite3` file in the store's `pre-migration/` folder and compacts it: snapshots from
earlier upgrades and the `harness-web-store-*` and `harness-app-stores-*` copies. Each keeps its schema version and
stays restorable as described below, but links issued before the upgrade no longer work after a restore; approvals
remain pending for owner decisions. A file in that folder that is not a SQLite database, and a symbolic link (its
target is left as it is), are skipped with a warning. While another process is reading or writing a snapshot,
startup stops with a `MigrationError` and keeps the cleanup pending. Once the other process is done, the
supervisor's next restart finishes the cleanup by itself.

If a step raises, that step is rolled back (its `user_version` bump with it), earlier steps stay applied, and
the daemon fails to start with a `MigrationError` naming the step and the backup path. Fixing the migration
and restarting resumes from the failed step.

There are no down-migrations. To roll back a release: stop the daemon, move `harness.sqlite3`, `harness.sqlite3-wal`
and `harness.sqlite3-shm` aside, copy the `pre-migration` file to `harness.sqlite3`, and start the older harness.

## Per-App stores

Each App's store (`<data dir>/apps/<app_id>/harness.sqlite3`, see [App API](app-api.md#where-an-apps-data-lives))
is a `Database` too. It runs the same steps when it opens, and a store that needs a numbered step gets its own
`<data dir>/apps/<app_id>/pre-migration/` backup. The one-time move of older App sessions out of the main store
backs up the main store to `<data dir>/pre-migration/harness-app-stores-<YYYYmmddTHHMMSS>.sqlite3` first. To roll
that move back, restore that file as above and delete `<data dir>/apps/`.

The next one-time move takes those App sessions' files (working directories, checkpoint snapshots, transcripts) out
of `<data dir>/workspaces/`, `checkpoints/` and `transcripts/` into the App's folder (`workspaces/`, `checkpoints/`,
`transcripts/` under `<data dir>/apps/<app_id>/`) and points each session's stored working directory there. Before
it changes an App's store it backs that store up to
`<data dir>/apps/<app_id>/pre-migration/harness-app-files-<YYYYmmddTHHMMSS>.sqlite3`. It moves the files first and
updates the paths last, so a start cut short is finished by the next one; a later start finds nothing to do. To roll
it back, stop the daemon, move the session folders and transcripts back to the owner's folders and restore that
backup over the App's `harness.sqlite3`.

<a id="web-store"></a>
### Stables' store

Stables is an App with its own store, `<data dir>/apps/app-web/harness.sqlite3` (#330 decision 4). At the
first start after the upgrade, right after the App sessions move above, every session left in the main store (the
owner's, whether started from Web, the CLI or the admin API, and the members') moves there with every row tied to
it: events, approvals, artifacts, checkpoints, App tool calls, smart reviews, review drafts and secret dismissals.
The search index is rebuilt in Web's store from the events. The step:

1. backs up the main store to `<data dir>/pre-migration/harness-web-store-<YYYYmmddTHHMMSS>.sqlite3` (never deleted
   automatically; a second attempt in the same second gets `-1`, `-2`, ...);
2. copies the rows in one transaction on Web's store, which compares its row counts with the main store's, table by
   table, and rolls back on any difference;
3. deletes the sessions from the main store, registers Web in the App registry (`api_keys` row `app-web`, kind
   `web`, no usable token) and records the move in the `web_store` meta key, all in one transaction.

It logs the counts before and after. If anything fails the main store is left as it was, the daemon keeps serving the
sessions from it, and the next start tries again. A later start finds no sessions in the main store and writes
nothing. Session files don't move: their rows already point at them, and working directories can be large.

`HARNESS_WEB_STORE_MIGRATION=dry-run` logs what would move (sessions and rows per table) and changes nothing: the
main store keeps serving the sessions. No new schema step is needed (Web's row uses the existing `api_keys` columns).

To roll the move back: stop the daemon, restore the `harness-web-store-*` backup over `harness.sqlite3` as above,
move `<data dir>/apps/app-web/` aside, and start the older harness.

Step 0050 (`app_retention`) adds `sessions.retention_days` and, on the App registry (`api_keys`), `retention_days`,
`erase_after` and `erased_at` (#330 decision 5).

Step 0051 (`end_users`) adds the `end_users` registry table (read through `db.for_app(app_id)`, so it lives in the App's
own store and goes with `drop_app`), `sessions.end_user` and `usage.end_user` (#365).

Step 0052 (`member_api_keys`) adds the `member_api_keys` table to the main store: one AES-GCM-sealed provider API key per
(member, backend) plus its last four characters (#393). The master key is `<data_dir>/member-keys.key`, outside the database.

Step 0053 (`audit_context`) adds `actor_kind`, `key_id`, `source`, `target_kind` and `metadata` to `account_audit`, so each
household/security audit row records who (credential, entry point) made the change. Rows written before it read as
`unknown`; no attribution is invented for them (#467).

Step 0057 (`hub_claim`) adds `api_keys.role` (empty for every existing key) and the `hub_claim` table, which holds at
most one row: the Hub key's id, display name, kind, origin and claim time, never a token or hash (#543). There is no
down-migration. Rolling back restores the pre-0057 snapshot, which has no Hub key and no `hub_claim`. Keys, settings and
audit rows written since the upgrade are lost with it.

Step 0063 (`stables_name`) renames the reserved `app-web` registry row from "Agent Harness Web" to "Stables", the
client's new name (#334 stage (d)). It changes only that default display name; the row's id, kind and store, and every
session in it, stay as they were. There is no down-migration: an older harness refuses a version-63 database
(`SchemaTooNewError`), so rolling back restores the pre-0063 snapshot as [above](#backups-and-rollback), which brings
back the old name. Keys, settings and sessions written since the upgrade are lost with it.

Step 0069 (`approval_used`) adds `approvals.used_at`, when an approval let its call run
([What an approval lets run](app-api.md#what-an-approval-lets-run)). Approvals given before the step count as used,
because the store does not say which of them already let their call run: a call that was approved but had not started is
asked again. A card nobody has answered yet stays, and can still be approved. There is no down-migration: an older
harness refuses the database (`SchemaTooNewError`), so rolling back restores the pre-0069 snapshots as
[above](#backups-and-rollback), one for every store: the main store and each store under `<data dir>/apps/`, Stables'
included, each from its own `pre-migration/` folder.
