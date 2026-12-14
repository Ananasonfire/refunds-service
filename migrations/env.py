from alembic import context
from sqlalchemy import Connection

from refunds_service.adapters.postgres import make_engine
from refunds_service.config import database_url_from_env


def migrate(connection: Connection) -> None:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(url=database_url_from_env(), literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        migrate(connection)
    else:
        engine = make_engine(database_url_from_env())
        try:
            with engine.connect() as connection:
                migrate(connection)
        finally:
            engine.dispose()
