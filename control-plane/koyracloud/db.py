"""SQLAlchemy engine/session wiring. SQLite by default, Postgres via DB_URL."""
from __future__ import annotations

import secrets

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


class Database:
    def __init__(self, db_url: str):
        connect_args = {"check_same_thread": False} if db_url.startswith("sqlite") else {}
        self.engine = create_engine(db_url, connect_args=connect_args, future=True)
        if db_url.startswith("sqlite"):
            self._enable_sqlite_concurrency()
        self._factory = sessionmaker(self.engine, expire_on_commit=False,
                                     class_=Session, future=True)

    def _enable_sqlite_concurrency(self) -> None:
        """WAL + busy_timeout so concurrent reads don't block writes and a writer
        waits for a contended lock instead of failing immediately with
        'database is locked'. The deployer streams build output line-by-line as
        UPDATEs to deploys.log, which under the default rollback journal would
        intermittently lose that race against any concurrent read and abort the
        deploy. Applied per-connection via a connect listener (pool-safe)."""
        @event.listens_for(self.engine, "connect")
        def _set_pragmas(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=15000")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.close()

    def create_all(self) -> None:
        # Import models so they register on Base.metadata before create_all.
        from koyracloud import models  # noqa: F401
        Base.metadata.create_all(self.engine)
        self._migrate()

    def _migrate(self) -> None:
        """Idempotent lightweight migrations for columns added after release
        (create_all only creates missing tables, never alters existing ones)."""
        insp = inspect(self.engine)
        if "apps" not in insp.get_table_names():
            return
        cols = {c["name"] for c in insp.get_columns("apps")}
        # apps gained a random subdomain_token (default-URL uniqueness) after
        # release; add it and backfill a token for every existing app.
        if "subdomain_token" not in cols:
            with self.engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE apps ADD COLUMN subdomain_token VARCHAR(16) DEFAULT ''"))
                ids = [r[0] for r in conn.execute(text("SELECT id FROM apps")).all()]
                for app_id in ids:
                    conn.execute(
                        text("UPDATE apps SET subdomain_token = :t WHERE id = :i"),
                        {"t": secrets.token_hex(3), "i": app_id})
        if "webhook_seen_at" not in cols:
            with self.engine.begin() as conn:
                conn.execute(text("ALTER TABLE apps ADD COLUMN webhook_seen_at DATETIME"))
        if "webhook_rejected_at" not in cols:
            with self.engine.begin() as conn:
                conn.execute(text("ALTER TABLE apps ADD COLUMN webhook_rejected_at DATETIME"))
        if "owner_login" not in cols:
            with self.engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE apps ADD COLUMN owner_login VARCHAR(128) DEFAULT ''"))
                # backfill ownership from the recorded notify owner where known
                if "app_notify" in insp.get_table_names():
                    conn.execute(text(
                        "UPDATE apps SET owner_login = COALESCE("
                        "(SELECT owner_login FROM app_notify WHERE app_notify.app_id = apps.id), '')"
                        " WHERE owner_login = '' OR owner_login IS NULL"))

        # users gained the GitHub App token columns after release.
        if "users" in insp.get_table_names():
            u_cols = {c["name"] for c in insp.get_columns("users")}
            for col, typ in (("github_token_encrypted", "TEXT DEFAULT ''"),
                             ("github_refresh_encrypted", "TEXT DEFAULT ''"),
                             ("github_token_expires_at", "DATETIME")):
                if col not in u_cols:
                    with self.engine.begin() as conn:
                        conn.execute(text(f"ALTER TABLE users ADD COLUMN {col} {typ}"))

        # deploys gained the image and the rebuild mark after release.
        if "deploys" in insp.get_table_names():
            d_cols = {c["name"] for c in insp.get_columns("deploys")}
            if "rebuild" not in d_cols:
                with self.engine.begin() as conn:
                    conn.execute(text(
                        "ALTER TABLE deploys ADD COLUMN rebuild BOOLEAN DEFAULT FALSE NOT NULL"))
            if "image" not in d_cols:
                with self.engine.begin() as conn:
                    if self.engine.dialect.name == "sqlite":    # see api_tokens below
                        conn.execute(text("BEGIN IMMEDIATE"))
                    conn.execute(text(
                        "ALTER TABLE deploys ADD COLUMN image VARCHAR(255) DEFAULT '' NOT NULL"))
                    # Older deploys: the last image built for the commit by then.
                    conn.execute(text(
                        "UPDATE deploys SET image = COALESCE((SELECT b.tag FROM built_images b "
                        "WHERE b.app_id = deploys.app_id "
                        "AND b.tag LIKE '%:' || substr(deploys.\"commit\", 1, 12) || '-%' "
                        "AND (deploys.finished_at IS NULL OR b.created_at <= deploys.finished_at) "
                        "ORDER BY b.id DESC LIMIT 1), '') "
                        "WHERE status IN ('live', 'superseded') AND \"commit\" <> ''"))

        # cron_jobs gained the alert mark after its release.
        if "cron_jobs" in insp.get_table_names() and "alerted" not in {
                c["name"] for c in insp.get_columns("cron_jobs")}:
            with self.engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE cron_jobs ADD COLUMN alerted BOOLEAN DEFAULT FALSE NOT NULL"))

        # api_tokens gained a scope, an expiry and an app list after release.
        if "api_tokens" in insp.get_table_names():
            t_cols = {c["name"] for c in insp.get_columns("api_tokens")}
            if "scope" not in t_cols:
                with self.engine.begin() as conn:
                    # Python's sqlite3 opens no transaction for an ALTER. Without
                    # this BEGIN, a crash before the UPDATE would leave the column
                    # in place and every existing token refused for good.
                    if self.engine.dialect.name == "sqlite":
                        conn.execute(text("BEGIN IMMEDIATE"))
                    conn.execute(text(
                        "ALTER TABLE api_tokens ADD COLUMN scope VARCHAR(16) "
                        "DEFAULT '' NOT NULL"))
                    # Runs once, with the column: tokens made before scopes were
                    # all admin tokens. A later row with no scope stays refused.
                    conn.execute(text("UPDATE api_tokens SET scope = 'admin'"))
            # DATETIME on SQLite; Postgres has no such type.
            when = Base.metadata.tables["api_tokens"].c.expires_at.type.compile(self.engine.dialect)
            for col, typ in (("expires_at", when),
                             ("app_ids", "TEXT DEFAULT '' NOT NULL")):
                if col not in t_cols:
                    with self.engine.begin() as conn:
                        conn.execute(text(f"ALTER TABLE api_tokens ADD COLUMN {col} {typ}"))

        # domain_certs gained ownership_verification columns after its release.
        if "domain_certs" in insp.get_table_names():
            dc_cols = {c["name"] for c in insp.get_columns("domain_certs")}
            for col in ("ownership_name", "ownership_value"):
                if col not in dc_cols:
                    with self.engine.begin() as conn:
                        conn.execute(text(
                            f"ALTER TABLE domain_certs ADD COLUMN {col} VARCHAR(255) DEFAULT ''"))

        # Older releases left every successful deploy at status "live" because
        # the deployer never demoted the prior live row. Keep only the newest
        # live deploy per app live; demote the rest. Idempotent.
        if "deploys" in insp.get_table_names():
            with self.engine.begin() as conn:
                conn.execute(text(
                    "UPDATE deploys SET status = 'superseded' "
                    "WHERE status = 'live' AND id NOT IN ("
                    "  SELECT MAX(id) FROM deploys WHERE status = 'live' "
                    "  GROUP BY app_id)"))

    def session(self) -> Session:
        return self._factory()
