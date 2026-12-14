import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    operator_tokens: Mapping[str, str] = field(repr=False)

    @classmethod
    def from_env(cls) -> "Settings":
        try:
            tokens = json.loads(os.environ["REFUNDS_OPERATOR_TOKENS"])
        except (KeyError, json.JSONDecodeError):
            raise ValueError("REFUNDS_OPERATOR_TOKENS must be a JSON object.") from None
        return cls(database_url_from_env(), tokens)

    def __post_init__(self) -> None:
        tokens = self.operator_tokens
        if (
            not isinstance(tokens, Mapping)
            or not tokens
            or any(
                not isinstance(operator, str)
                or not operator.strip()
                or not operator.isprintable()
                or len(operator) > 128
                or not isinstance(token, str)
                or not token
                or not token.isascii()
                or any(not 33 <= ord(character) <= 126 for character in token)
                for operator, token in tokens.items()
            )
        ):
            raise ValueError("Configure operator IDs and printable tokens without spaces.")
        if len(set(tokens.values())) != len(tokens):
            raise ValueError("Assign a distinct token to each operator.")


def database_url_from_env() -> str:
    try:
        return os.environ["REFUNDS_DATABASE_URL"]
    except KeyError:
        raise ValueError("Set REFUNDS_DATABASE_URL to a PostgreSQL connection URL.") from None
