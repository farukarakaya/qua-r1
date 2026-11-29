# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Alembic migration environment for the ``qua`` and ``wiki`` schemas."""

from __future__ import annotations

from alembic import context
from sqlalchemy import engine_from_config, pool, text

from trading_r1.saas.models import metadata
from trading_r1.saas.wiki.models import wiki_metadata

target_metadata = (wiki_metadata, metadata)


def run_migrations_offline() -> None:
    url = context.config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        include_schemas=True,
        version_table_schema="qua",
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = context.config.attributes.get("connection")
    if connectable is not None:
        connectable.execute(text("CREATE SCHEMA IF NOT EXISTS qua"))
        context.configure(
            connection=connectable,
            target_metadata=target_metadata,
            include_schemas=True,
            version_table_schema="qua",
        )
        with context.begin_transaction():
            context.run_migrations()
        return

    section = context.config.get_section(context.config.config_ini_section) or {}
    engine = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with engine.connect() as connection:
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS qua"))
        connection.commit()
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            include_schemas=True,
            version_table_schema="qua",
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
