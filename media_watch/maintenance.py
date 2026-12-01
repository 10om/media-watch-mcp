"""Bounded local retention for evidence history. Live citations are pinned."""
from datetime import datetime, timedelta, timezone



def event_floor(db, lane, ident):
    found=db.execute("SELECT value FROM meta WHERE key=?",(f"history-floor:{lane}:{ident}",)).fetchone()
    return int(found[0]) if found else 0


def _floor(db,lane,ident,seq):
    db.execute("""INSERT INTO meta VALUES (?,?) ON CONFLICT(key)
                  DO UPDATE SET value=max(CAST(value AS INTEGER),CAST(excluded.value AS INTEGER))""",
               (f"history-floor:{lane}:{ident}",seq))


def prune(store, *, days=90, limit=500, apply=False):
    if not 30<=days<=36500 or not 1<=limit<=5000:
        raise ValueError("retention must be at least 30 days and limit must be 1–5000")
    before=datetime.now(timezone.utc)-timedelta(days=days)
    date=before.isoformat(timespec="seconds")
    stamp=before.timestamp()
    removed={}
    with store.connect(write=apply) as db:
        pending=limit
        def batch(label, query, params, delete, lane=None):
            nonlocal pending
            if not pending:
                return
            rows=db.execute(query+" LIMIT ?",(*params,pending)).fetchall()
            removed[label]=len(rows)
            pending-=len(rows)
            if apply:
                for row in rows:
                    if lane:
                        _floor(db,lane,row[1],row[0])
                    db.execute(delete,(row[0],))

        batch("samples","SELECT key FROM research_samples WHERE expires<? ORDER BY expires",
              (datetime.now(timezone.utc).timestamp(),),"DELETE FROM research_samples WHERE key=?")
        batch("watch_events","SELECT seq,watch FROM events WHERE observed_at<? ORDER BY seq",
              (date,),"DELETE FROM events WHERE seq=?",lane="watch")
        batch("monitor_events","""SELECT e.seq,e.monitor FROM research_monitor_events e
              JOIN research_jobs j ON j.id=e.job WHERE j.state<>'queued' AND j.created<? ORDER BY e.seq""",
              (stamp,),"DELETE FROM research_monitor_events WHERE seq=?",lane="monitor")
        if pending:
            jobs=db.execute("""SELECT j.id FROM research_jobs j WHERE j.state<>'queued' AND j.created<?
                         AND NOT EXISTS (SELECT 1 FROM research_monitor_events e WHERE e.job=j.id)
                         ORDER BY j.created LIMIT ?""",(stamp,pending)).fetchall()
            pending-=len(jobs)
            removed["research_jobs"]=len(jobs)
            if apply:
                for (job,) in jobs:
                    db.execute("DELETE FROM research_tasks WHERE job=?",(job,))
                    db.execute("DELETE FROM research_leads WHERE job=?",(job,))
                    db.execute("DELETE FROM research_jobs WHERE id=?",(job,))
        batch("bili_jobs","SELECT id FROM bili_evidence_jobs WHERE next_at IS NULL AND updated_at<? ORDER BY updated_at",
              (date,),"DELETE FROM bili_evidence_jobs WHERE id=?")
        # A revision is historical only if its immediate successor was already
        # visible at the start of the retention period. Preserve citations in
        # all retained jobs and events, including passages pinned to older snapshots.
        batch("revisions","""SELECT r.seq FROM revisions r
            WHERE r.observed_at<? AND (SELECT newer.observed_at FROM revisions newer
                WHERE newer.ref=r.ref AND newer.seq>r.seq ORDER BY newer.seq LIMIT 1)<?
              AND NOT EXISTS (SELECT 1 FROM events e WHERE e.revision=r.seq)
              AND NOT EXISTS (SELECT 1 FROM research_leads l WHERE l.ref=r.ref AND
                  (json_extract(l.data,'$.snapshot_ref')=r.seq OR EXISTS
                    (SELECT 1 FROM json_each(l.data,'$.matches') m WHERE json_extract(m.value,'$.snapshot_ref')=r.seq)))
              AND NOT EXISTS (SELECT 1 FROM research_monitor_events e WHERE json_extract(e.payload,'$.snapshot_ref')=r.seq)
              AND NOT EXISTS (SELECT 1 FROM research_tasks t WHERE t.status IN ('pending','running')
                  AND json_extract(t.spec,'$.item_ref')=r.ref)
              AND NOT EXISTS (SELECT 1 FROM bili_evidence_jobs b, json_each(b.work,'$.items') i
                  WHERE json_extract(i.value,'$.item_ref')=r.ref OR EXISTS
                    (SELECT 1 FROM json_each(i.value,'$.leads') lead WHERE json_extract(lead.value,'$.snapshot_ref')=r.seq))
              AND NOT EXISTS (SELECT 1 FROM research_samples s,json_each(s.result,'$.items') i
                  WHERE json_extract(i.value,'$.snapshot_ref')=r.seq)
            ORDER BY r.seq""",(date,date),"DELETE FROM revisions WHERE seq=?")
    return {"status":"ok","applied":apply,"retention_days":days,"counts":removed,
            "limit_reached":pending==0}
