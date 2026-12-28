"""FastAPI routers for Crosstalk."""

from __future__ import annotations

from fastapi import HTTPException

from .. import db


def get_room(slug: str) -> dict:
    with db.db_session() as conn:
        row = conn.execute("SELECT * FROM rooms WHERE slug=?", (slug,)).fetchone()
    if row is None:
        raise HTTPException(404, "Room not found")
    return dict(row)
