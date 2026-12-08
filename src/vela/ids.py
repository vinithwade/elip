"""UUID parsing at the HTTP boundary.

asyncpg maps Postgres uuid to `uuid.UUID`, so route parameters must be converted before
they reach a query. Doing it in one place keeps the error shape consistent.
"""

from __future__ import annotations

import uuid

from .errors import ApiError


def parse_uuid(value: str | uuid.UUID, field: str = "id") -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ApiError(422, f"invalid-{field}", f"{field} is not a valid id") from exc
