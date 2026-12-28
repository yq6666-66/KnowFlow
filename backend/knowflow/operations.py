"""Aggregate terminal requests only. Never expose a user, session or question."""

from .db import db


def window_status(windows):
    if len(windows) != 2 or any(w["finished"] < 20 for w in windows):
        return "low_volume"
    if all(w["failed"] * 20 >= w["finished"] for w in windows):
        return "alert"
    if any(w["failed"] for w in windows):
        return "observe"
    return "clear"


def health_summary():
    with db() as c:
        windows = c.execute("""
          WITH bins AS (
            SELECT date_bin('5 minutes', now(), '2000-01-01'::timestamptz)
                - step * interval '5 minutes' AS start_at
            FROM generate_series(1,2) step
          ), results AS (
            SELECT t.state, t.created_at+tr.duration_ms*interval '1 millisecond' finished_at,tr.duration_ms
            FROM turns t JOIN traces tr USING(turn_id)
            WHERE t.created_at>=now()-interval '20 minutes' AND tr.duration_ms IS NOT NULL
            AND t.state NOT IN ('cancelled','superseded','queued','running','reviewing')
          )
          SELECT start_at,count(r.state) finished,
            count(*) FILTER (WHERE r.state='failed') failed,
            count(*) FILTER (WHERE r.state='sources_only') sources_only,
            count(*) FILTER (WHERE r.state='partial') partial,
            percentile_disc(0.95) WITHIN GROUP (ORDER BY r.duration_ms) p95_ms
          FROM bins LEFT JOIN results r ON r.finished_at>=start_at AND r.finished_at<start_at+interval '5 minutes'
          GROUP BY start_at ORDER BY start_at""").fetchall()
        current = c.execute("""
            SELECT count(*) FILTER(WHERE state='queued') queued,
              count(*) FILTER(WHERE state IN ('running','reviewing')) active,
              count(*) FILTER(WHERE deadline<now()) overdue,
              (SELECT count(*) FROM ingest_jobs WHERE status IN ('queued','processing')) ingest,
              (SELECT count(*) FROM emergency_audit WHERE replayed_at IS NULL) audit_pending,
              (SELECT count(*) FROM deepseek_attempts WHERE reserved_micro>0) unconfirmed
            FROM turns WHERE state IN ('queued','running','reviewing')""").fetchone()
        return {
            "windows": windows,
            "current": current,
            "signal": window_status(windows),
        }
