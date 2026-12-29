"""Incident and evidence persistence."""

import sqlite3
from contextlib import closing
from datetime import datetime
from uuid import UUID

from ..domain import Evidence, Incident
from .database import connect


def save_incident(incident:Incident) -> None:
    with closing(connect()) as conn, conn:
        conn.execute("""
            INSERT INTO incident (
                incident_id,
                affected_service,
                summary,
                status
            ) VALUES (?, ?, ?, ?)
        """, (
            str(incident.incident_id),
            incident.affected_service,
            incident.summary,
            incident.status,
        ),    
    )


def find_incident(incident_id:UUID) -> Incident | None:
    with closing(connect()) as conn, conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM incident WHERE incident_id = ?",
            (str(incident_id),),
        ).fetchone()
        
    if row is None:
        return None
    
    incident = Incident(
        incident_id=UUID(row["incident_id"]),
        affected_service=row["affected_service"],
        summary=row["summary"],
    )
    incident.status = row["status"]
    return incident


def save_incident_evidence(incident_id: UUID, evidence: Evidence) -> None:
    """保存证据，并记录它属于哪起事故。"""
    with closing(connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO incident_evidence (
                evidence_id, incident_id, run_id, source, summary, collected_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(evidence.evidence_id),
                str(incident_id),
                str(evidence.run_id),
                evidence.source,
                evidence.summary,
                evidence.collected_at.isoformat(),
            ),
        )


def list_incident_evidence(incident_id: UUID) -> list[Evidence]:
    """按采集时间读取这起事故的历史证据。"""
    with closing(connect()) as conn, conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT evidence_id, run_id, source, summary, collected_at
            FROM incident_evidence
            WHERE incident_id = ?
            ORDER BY collected_at, evidence_id
            """,
            (str(incident_id),),
        ).fetchall()

    return [
        Evidence(
            evidence_id=UUID(row["evidence_id"]),
            run_id=UUID(row["run_id"]),
            source=row["source"],
            summary=row["summary"],
            collected_at=datetime.fromisoformat(row["collected_at"]),
        )
        for row in rows
    ]
