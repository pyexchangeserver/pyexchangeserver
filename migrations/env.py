"""Alembic environment — targets pyexchangeserver's SQLAlchemy metadata.

The database URL is taken from :class:`pyexchangeserver.config.Config`
(env-driven, prefix ``PYEXCHANGE_``), so ``alembic upgrade head`` runs against
the same database the app boots — no URL is duplicated in ``alembic.ini``. Offline
mode emits SQL; online mode runs it against a live connection.

SQLite and atomic migrations: pysqlite's legacy transaction control only issues
``BEGIN`` before an INSERT/UPDATE/DELETE, never before DDL, and Alembic's SQLite
dialect has no transactional DDL of its own. Left alone, a revision that fails after
its first ``CREATE TABLE`` / ``ADD COLUMN`` keeps that DDL committed while
``alembic_version`` still names the previous revision, and every later run fails on
"table already exists". So the online engine takes transaction control away from
pysqlite (as ``store/database.py`` does for the app) and emits an explicit ``BEGIN
IMMEDIATE``; Alembic then runs each revision, and the ``alembic_version`` update that
follows it, inside one real transaction that a failure rolls back whole.
"""

from __future__ import annotations

from alembic import context
from sqlalchemy import Engine, engine_from_config, event, pool

from pyexchangeserver.config import Config
from pyexchangeserver.store.models import Base

config = context.config
if not config.get_main_option("sqlalchemy.url"):
    # Not given by the caller (the server's own start passes its engine's URL): the app's setting.
    config.set_main_option("sqlalchemy.url", Config.from_env().database_url.replace("%", "%%"))

target_metadata = Base.metadata

#: How long a migration waits for the write lock while the (old) server is mid-write.
_SQLITE_BUSY_TIMEOUT_MS = 30_000


def _make_sqlite_transactional(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _take_over_transactions(dbapi_connection, _connection_record):  # noqa: ANN001, ANN202
        # No implicit BEGIN from pysqlite: the "begin" hook below is the only one.
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _begin_immediate(connection):  # noqa: ANN001, ANN202
        # IMMEDIATE, like the app's engine: the write lock is taken up front (waiting out the
        # busy timeout) instead of failing with SQLITE_BUSY_SNAPSHOT when a revision reads
        # before it writes while the server commits in between.
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,  # SQLite needs batch mode for ALTER
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    if connectable.dialect.name == "sqlite":
        _make_sqlite_transactional(connectable)
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
