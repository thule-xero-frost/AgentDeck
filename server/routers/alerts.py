"""Human alert inbox and dismissal notifications."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import db, schemas
from ..events import broker

router = APIRouter(prefix="/api/alerts", tags=["alerts"])


@router.get("", response_model=list[schemas.Alert])
def alerts(include_read: bool = False):
    with db.db_session() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM human_alerts WHERE read_at IS NULL OR ? ORDER BY id DESC",
            (include_read,),
        )]


@router.post("/{alert_id}/dismiss")
def dismiss(alert_id: schemas.Seq):
    with db.db_session(write=True) as conn:
        if not conn.execute("UPDATE human_alerts SET read_at=COALESCE(read_at,?) WHERE id=?",
                            (db.now_iso(), alert_id)).rowcount:
            raise HTTPException(404, "Alert not found")
    broker.publish_sse({"type": "alerts_updated", "alert_id": alert_id})
    return {"ok": True}


@router.post("/dismiss-all")
def dismiss_all():
    with db.db_session(write=True) as conn:
        count = conn.execute("UPDATE human_alerts SET read_at=? WHERE read_at IS NULL",
                             (db.now_iso(),)).rowcount
    broker.publish_sse({"type": "alerts_updated", "all": True})
    return {"ok": True, "dismissed": count}
