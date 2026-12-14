import os

from alembic import context
from sqlalchemy import Connection

from refunds_common.database import make_engine


def migrate(connection: Connection) -> None:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(url=os.environ["REFUNDS_PROVIDER_DATABASE_URL"], literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        migrate(connection)
    else:
        engine = make_engine(os.environ["REFUNDS_PROVIDER_DATABASE_URL"])
        try:
            with engine.connect() as connection:
                migrate(connection)
        finally:
            engine.dispose()
