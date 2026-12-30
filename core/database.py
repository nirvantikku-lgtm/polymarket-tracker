"""Additive migrations for existing paper accounts."""


def migrate(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS ledger_migrations(version INTEGER PRIMARY KEY)"
    )
    if db.execute("SELECT 1 FROM ledger_migrations WHERE version=17").fetchone():
        return
    db.executescript("""
    BEGIN IMMEDIATE;
    CREATE TABLE IF NOT EXISTS ledger_migrations(version INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS fill_checks(
        signal_id TEXT PRIMARY KEY REFERENCES signals(id),
        checked_at REAL NOT NULL, decision TEXT NOT NULL, details TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS forecast_retries(
        strategy TEXT, event_id TEXT, failures INTEGER NOT NULL, retry_at REAL NOT NULL,
        PRIMARY KEY(strategy,event_id));
    CREATE INDEX IF NOT EXISTS signals_event_fill ON signals(event_id) WHERE fill IS NOT NULL;
    INSERT OR IGNORE INTO ledger_migrations VALUES(17);
    COMMIT;
    """)
