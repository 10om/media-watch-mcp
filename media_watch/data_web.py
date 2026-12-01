"""Loopback-only viewer. Its database connections cannot modify the index."""
from contextlib import closing
from http.server import ThreadingHTTPServer
from importlib.resources import files
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

from .accounts import Handler as LocalHandler
from .store import Store
from .tags import content_hash, effective

TABLES = ("items", "revisions", "evidence", "item_tags", "tag_batches",
          "item_queries", "sources", "schedules", "collector_runs")
ASSETS = {
    "/": ("data.html", "text/html"),
    "/data.css": ("data.css", "text/css"),
    "/data.js": ("data.js", "text/javascript"),
}
LATEST = """
WITH current AS (
    SELECT i.*,r.seq,r.data,r.observed_at,r.content_hash
    FROM items i JOIN revisions r ON r.seq=(
        SELECT rr.seq FROM revisions rr WHERE rr.ref=i.ref ORDER BY rr.seq DESC LIMIT 1)
    WHERE i.withdrawn=0
), ranked AS (
    SELECT t.ref,t.value,row_number() OVER (
        PARTITION BY t.ref ORDER BY (t.origin='human') DESC,t.id DESC) AS rank
    FROM item_tags t JOIN current c USING(ref)
    WHERE t.name='value' AND t.active=1
          AND (?='' OR t.rubric=?) AND (t.origin='human' OR t.content_hash=c.content_hash)
), visible AS (
    SELECT c.*, json_extract(r.value,'$') AS value FROM current c
    LEFT JOIN ranked r ON r.ref=c.ref AND r.rank=1
)
"""


def connect(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    return db


def records(rows):
    return [dict(row) for row in rows]


def dashboard(db, rubric):
    counts = dict(db.execute(LATEST + """
        SELECT count(*) AS items,count(value) AS tagged,count(*)-count(value) AS untagged,
               max(observed_at) AS last_observed FROM visible
    """, (rubric, rubric)).fetchone())
    tables = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in TABLES}
    return {**counts, "tables": tables, "tags": tables["item_tags"],
            "sources": records(db.execute("""
                SELECT s.source,s.source_kind,count(i.ref) AS items,s.last_success,s.error
                FROM sources s LEFT JOIN items i ON i.source=s.source AND i.withdrawn=0
                GROUP BY s.source ORDER BY items DESC,s.source
            """)),
            "values": records(db.execute(LATEST + """
                SELECT value,count(*) AS items FROM visible WHERE value IS NOT NULL GROUP BY value
            """, (rubric, rubric))),
            "runs": records(db.execute("""
                SELECT name,observed_at,json_extract(result,'$.status') AS status,
                       json_extract(result,'$.reason') AS reason FROM collector_runs
                ORDER BY observed_at DESC,name LIMIT 12
            """))}


def items(db, rubric, query, source, tagged, offset):
    rows = db.execute(LATEST + """
        SELECT * FROM visible WHERE (?='' OR source=?)
        AND (?='' OR instr(lower(json_extract(data,'$.title')),lower(?))>0 OR instr(lower(native_id),lower(?))>0)
        AND (?='' OR (value IS NOT NULL)=?)
        ORDER BY seq DESC LIMIT 26 OFFSET ?
    """, (rubric, rubric, source, source, query, query, query, tagged, tagged == "yes", offset)).fetchall()
    return {"items": [{**Store.summary(row, json.loads(row["data"])), "value": row["value"]} for row in rows[:25]],
            "next_offset": offset + 25 if len(rows) > 25 else None}


def item(db, ref, rubric, snapshot, offset, evidence_offset, query_offset):
    row, status = Store.revision(db, ref, snapshot)
    if not row:
        return {"status": status}
    doc = json.loads(row["data"])
    current, _ = Store.revision(db, ref, None)
    if not rubric:
        rubrics = [entry[0] for entry in db.execute(
            "SELECT DISTINCT rubric FROM item_tags WHERE ref=? AND active=1 ORDER BY rubric LIMIT 100", (ref,))]
    else:
        rubrics = [rubric]
    score_hash = current["content_hash"]
    if not score_hash and rubrics:
        current_doc = json.loads(current["data"])
        score_hash = content_hash(current_doc["title"], Store.evidence_map(db, current["seq"]))
    evidence = {}
    evidence_rows = db.execute("""
        SELECT section,data FROM evidence WHERE seq=? ORDER BY section,pos LIMIT 51 OFFSET ?
    """, (row["seq"], evidence_offset)).fetchall()
    for entry in evidence_rows[:50]:
        evidence.setdefault(entry["section"], []).append(json.loads(entry["data"]))
    history = records(db.execute("""
        SELECT seq,observed_at,json_extract(data,'$.title') AS title,content_hash
        FROM revisions WHERE ref=? ORDER BY seq DESC LIMIT 26 OFFSET ?
    """, (ref, offset)))
    queries = records(db.execute("""
        SELECT query,first_seen,last_seen FROM item_queries
        WHERE ref=? ORDER BY last_seen DESC,query LIMIT 51 OFFSET ?
    """, (ref, query_offset)))
    return {"status": "ok", **Store.summary(row, doc), "coverage": doc.get("coverage", {}),
            "evidence": evidence, "queries": queries[:50],
            "next_evidence_offset": evidence_offset + 50 if len(evidence_rows) > 50 else None,
            "next_query_offset": query_offset + 50 if len(queries) > 50 else None,
            "tags": {key: effective(db, ref, key, score_hash) for key in rubrics},
            "revisions": history[:25], "next_offset": offset + 25 if len(history) > 25 else None}


def tags(db, rubric, offset, batch_offset):
    labels = records(db.execute("""
        SELECT rubric,model,origin,name,value,count(*) AS total,sum(active) AS active
        FROM item_tags WHERE (?='' OR rubric=?) GROUP BY rubric,model,origin,name,value
        ORDER BY total DESC,rubric,model,origin,name,value LIMIT 51 OFFSET ?
    """, (rubric, rubric, offset)))
    batches = records(db.execute("""
        SELECT day,rubric,model,count(*) AS assessed FROM tag_batches WHERE (?='' OR rubric=?)
        GROUP BY day,rubric,model ORDER BY day DESC,rubric,model LIMIT 51 OFFSET ?
    """, (rubric, rubric, batch_offset)))
    return {"labels": labels[:50], "batches": batches[:50],
            "next_offset": offset + 50 if len(labels) > 50 else None,
            "next_batch_offset": batch_offset + 50 if len(batches) > 50 else None,
            "field_usage": records(db.execute("""
                SELECT name,count(*) AS total,sum(active) AS active FROM item_tags
                WHERE (?='' OR rubric=?) GROUP BY name ORDER BY total DESC,name
            """, (rubric, rubric))),
            "untagged": db.execute(LATEST + "SELECT count(*) FROM visible WHERE value IS NULL",
                                   (rubric, rubric)).fetchone()[0]}


def sample(db, table):
    if table not in TABLES:
        raise ValueError("unknown_table")
    # Only collector outcome fields are needed here, never the serialized run payload.
    fields = ("name,observed_at,"
              "json_extract(result,'$.status') AS status,json_extract(result,'$.reason') AS reason"
              if table == "collector_runs" else "*")
    rows = db.execute(f"SELECT {fields} FROM {table} LIMIT 50")
    return {"table": table, "count": db.execute(f"SELECT count(*) FROM {table}").fetchone()[0],
            "columns": [column[0] for column in rows.description],
            "rows": [[value[:500] + "…" if isinstance(value, str) and len(value)>500 else value
                      if isinstance(value, (int, float, str)) or value is None else "[binary]"
                      for value in row] for row in rows]}


class Handler(LocalHandler):
    def do_GET(self):
        if not self.allowed():
            return self.send_value(403, {"reason": "local_origin_required"})
        path = urlsplit(self.path)
        if path.path in ASSETS:
            name, kind = ASSETS[path.path]
            data = files("media_watch").joinpath("data_ui", name).read_text(encoding="utf-8")
            return self.send_value(200, data, kind)
        try:
            params = parse_qs(path.query, max_num_fields=12)
            def arg(name):
                return params.get(name, [""])[0]

            def offset(name):
                value = int(arg(name) or "0")
                if not 0 <= value < 2**63 - 100:
                    raise ValueError("invalid_offset")
                return value

            rubric = arg("rubric")
            if rubric and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", rubric):
                raise ValueError("invalid_rubric")
            with closing(connect(self.server.database)) as db:
                db.execute("BEGIN")
                if path.path == "/api/summary":
                    result = dashboard(db, rubric)
                elif path.path == "/api/items":
                    result = items(db, rubric, arg("q")[:220], arg("source")[:64], arg("tagged"), offset("offset"))
                elif path.path == "/api/item":
                    ref = arg("ref")
                    if not re.fullmatch(r"[0-9a-f]{64}", ref):
                        raise ValueError("invalid_reference")
                    result = item(db, ref, rubric, offset("snapshot") or None, offset("offset"),
                                  offset("evidence_offset"), offset("query_offset"))
                elif path.path == "/api/tags":
                    result = tags(db, rubric, offset("offset"), offset("batch_offset"))
                elif path.path == "/api/table":
                    result = sample(db, arg("name"))
                else:
                    return self.send_value(404, {"reason": "not_found"})
        except ValueError:
            return self.send_value(400, {"reason": "invalid_filters"})
        except sqlite3.Error:
            return self.send_value(503, {"reason": "index_unavailable"})
        return self.send_value(200, result)

    def do_POST(self):
        self.send_value(405, {"reason": "read_only"})


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, path, port):
        self.database = path
        super().__init__(("127.0.0.1", port), Handler)
        self.host = "127.0.0.1" if self.server_port == 80 else f"127.0.0.1:{self.server_port}"


def serve(path, port):
    with Server(path, port) as app:
        print(f"Media Watch data console: http://{app.host}/", flush=True)
        app.serve_forever()
