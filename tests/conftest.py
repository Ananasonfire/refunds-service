import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.engine import make_url

from payment_simulator.seed import seed_provider_payments
from refunds_common.database import make_engine
from refunds_common.demo import DEMO_PAYMENTS
from refunds_service.config import Settings
from refunds_service.main import create_app
from refunds_service.seed import seed_demo_payment

TOKEN = "local-test-token"


@dataclass(frozen=True)
class PostgresDatabase:
    engine: Engine
    settings: Settings
    application_name: str


@dataclass(frozen=True)
class SimulatorDatabase:
    engine: Engine
    url: str


@contextmanager
def migrated_schema(url, section):
    schema = f"refund_test_{uuid4().hex}"
    admin = make_engine(url)
    test_url = (
        make_url(url)
        .update_query_dict(
            {
                "options": f"-csearch_path={schema} -cstatement_timeout=15000",
                "application_name": schema,
            }
        )
        .render_as_string(hide_password=False)
    )
    engine = make_engine(test_url)
    try:
        with admin.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        config = Config(
            str(Path(__file__).resolve().parents[1] / "alembic.ini"), ini_section=section
        )
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        yield engine, test_url, schema
    finally:
        engine.dispose()
        try:
            with admin.begin() as connection:
                connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            admin.dispose()


@pytest.fixture
def database():
    url = os.environ.get("REFUNDS_TEST_DATABASE_URL")
    if url is None:
        pytest.skip("Set REFUNDS_TEST_DATABASE_URL to run PostgreSQL integration tests.")
    with migrated_schema(url, "alembic") as (engine, test_url, schema):
        for fixture in DEMO_PAYMENTS:
            seed_demo_payment(engine, fixture)
        yield PostgresDatabase(engine, Settings(test_url, {"support-01": TOKEN}), schema)


@pytest.fixture
def simulator_database():
    url = os.environ.get("REFUNDS_TEST_PROVIDER_DATABASE_URL")
    if url is None:
        pytest.skip("Set REFUNDS_TEST_PROVIDER_DATABASE_URL to test the simulator database.")
    if app_url := os.environ.get("REFUNDS_TEST_DATABASE_URL"):
        service, simulator = make_url(app_url), make_url(url)
        assert (service.host, service.port, service.database) != (
            simulator.host,
            simulator.port,
            simulator.database,
        ), "Supply a separate PostgreSQL database for the simulator."
    with migrated_schema(url, "simulator") as (engine, test_url, _):
        seed_provider_payments(engine)
        yield SimulatorDatabase(engine, test_url)


@pytest.fixture
def client(database):
    with TestClient(
        create_app(database.settings), headers={"Authorization": f"Bearer {TOKEN}"}
    ) as test_client:
        yield test_client
