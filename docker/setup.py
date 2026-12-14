import os
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import Engine
from sqlalchemy.engine import URL, make_url

from payment_simulator.seed import seed_provider_payments
from refunds_common.database import make_engine
from refunds_common.demo import DEMO_PAYMENTS
from refunds_service.seed import seed_demo_payment

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def provision_databases(admin: URL, app: URL, provider: URL) -> None:
    if not app.username or not provider.username or not admin.database or not provider.database:
        raise ValueError(
            "Database URLs must specify the application and simulator roles and databases."
        )
    if (
        admin.database == provider.database
        or len({admin.username, app.username, provider.username}) < 3
    ):
        raise ValueError(
            "Use separate roles and databases for the refund service and the simulator."
        )
    dsn = admin.set(drivername="postgresql", database="postgres").render_as_string(
        hide_password=False
    )
    with psycopg.connect(dsn, autocommit=True) as connection:
        for role in (app, provider):
            if not role.username or not role.password:
                raise ValueError("Configure passwords for the local database roles.")
            if not connection.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role.username,)
            ).fetchone():
                connection.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(role.username), sql.Literal(role.password)
                    )
                )
        if not connection.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (provider.database,)
        ).fetchone():
            connection.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(provider.database), sql.Identifier(provider.username)
                )
            )
        for database, role_name in (
            (admin.database, app.username),
            (provider.database, provider.username),
        ):
            connection.execute(
                sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(
                    sql.Identifier(database)
                )
            )
            connection.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(database), sql.Identifier(role_name)
                )
            )


def migrate(engine: Engine, section: str) -> None:
    config = Config(str(ALEMBIC_INI), ini_section=section)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def main() -> None:
    admin = make_url(os.environ["REFUNDS_ADMIN_DATABASE_URL"])
    app = make_url(os.environ["REFUNDS_DATABASE_URL"])
    provider = make_url(os.environ["REFUNDS_PROVIDER_DATABASE_URL"])
    if app.database != admin.database:
        raise ValueError("The bootstrap owner and application must use the same refunds database.")
    provision_databases(admin, app, provider)
    service_engine = make_engine(admin.render_as_string(hide_password=False))
    provider_engine = make_engine(provider.render_as_string(hide_password=False))
    try:
        migrate(service_engine, "alembic")
        for fixture in DEMO_PAYMENTS:
            seed_demo_payment(service_engine, fixture)
        migrate(provider_engine, "simulator")
        seed_provider_payments(provider_engine)

        # Stage-one installations own existing tables with the bootstrap role.
        # The API and worker use scoped grants on those same tables.
        with service_engine.begin() as connection:
            role = connection.dialect.identifier_preparer.quote(app.username)
            for grant in (
                "USAGE ON SCHEMA public",
                "SELECT ON payments, alembic_version",
                "UPDATE (created_at) ON payments",  # SELECT FOR UPDATE requires UPDATE privilege.
                "SELECT, INSERT, UPDATE ON refunds, refund_commands",
                "SELECT, INSERT, UPDATE ON refund_worker_events",
                "SELECT, INSERT ON refund_audit",
                "USAGE ON SEQUENCE refund_audit_id_seq",
            ):
                connection.exec_driver_sql(f"GRANT {grant} TO {role}")
    finally:
        provider_engine.dispose()
        service_engine.dispose()


if __name__ == "__main__":
    main()
