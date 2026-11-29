"""Read/write loaders for the eval table."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ...models import Eval


# ---------------------------------------------------------------------------
# Row mapper
# ---------------------------------------------------------------------------


def row_to_eval(row: dict[str, Any]) -> Eval:
    created_at = row["created_at"]
    if not isinstance(created_at, datetime):
        created_at = datetime.fromisoformat(str(created_at))
    return Eval(
        eval_id=str(row["eval_id"]),
        host_id=str(row["host_id"]),
        user_guidance=str(row.get("user_guidance") or ""),
        dataset_id=str(row["dataset_id"]),
        rubric_id=str(row["rubric_id"]),
        created_at=created_at.replace(tzinfo=timezone.utc)
        if created_at.tzinfo is None
        else created_at,
    )


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------


async def insert_eval(
    pool: Any,
    *,
    eval_id: str,
    host_id: str,
    user_guidance: str,
    dataset_id: str,
    rubric_id: str,
) -> Eval:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO eval
                    (eval_id, host_id, user_guidance, dataset_id, rubric_id)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING *
                """,
                (eval_id, host_id, user_guidance, dataset_id, rubric_id),
            )
            return row_to_eval(await cursor.fetchone())


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


async def list_evals(
    pool: Any,
    *,
    limit: int = 50,
    offset: int = 0,
) -> list[Eval]:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM eval ORDER BY created_at DESC LIMIT %s OFFSET %s",
                (limit, offset),
            )
            return [row_to_eval(r) for r in await cursor.fetchall()]


async def get_eval(pool: Any, eval_id: str) -> Eval | None:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute("SELECT * FROM eval WHERE eval_id = %s", (eval_id,))
            row = await cursor.fetchone()
            return row_to_eval(row) if row else None


async def delete_eval(pool: Any, eval_id: str) -> bool:
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await cursor.execute(
                "DELETE FROM eval WHERE eval_id = %s", (eval_id,)
            )
            return cursor.rowcount > 0
