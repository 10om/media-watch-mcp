"""Single-user durable store. Each delivery page reads one committed snapshot."""
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import re
from pathlib import Path
import secrets
import sqlite3
import time
import unicodedata

from .models import Batch, Item, SECTIONS
from . import tags as tagging


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fold(text):
    return unicodedata.normalize("NFKC", text).casefold()


METRIC_NUMBER=re.compile(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?")


def metric_match(text,term):
    if not METRIC_NUMBER.fullmatch(term):
        return term in text
    return bool(METRIC_NUMBER.fullmatch(text) and Decimal(text.replace(",",""))==Decimal(term.replace(",","")))


def search_tokens(text):
    tokens=[]
    for run in re.findall(r"[\u3400-\u9fff]+|[^\W_]+",fold(text),re.UNICODE):
        if re.fullmatch(r"[\u3400-\u9fff]+",run):
            tokens.extend([run] if len(run)==1 else [run[i:i+2] for i in range(len(run)-1)])
        else:
            tokens.append(run)
    return list(dict.fromkeys(tokens))


def search_token_groups(text):
    """Require each word/run, accepting any overlapping bigram within a Chinese run."""
    groups=[]
    for run in re.findall(r"[\u3400-\u9fff]+|[^\W_]+",fold(text),re.UNICODE):
        if re.fullmatch(r"[\u3400-\u9fff]+",run) and len(run)>1:
            groups.append(list(dict.fromkeys(run[i:i+2] for i in range(len(run)-1))))
        else:
            groups.append([run])
    return groups


SCHEMA_V1 = """
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sources(
                    source TEXT PRIMARY KEY, last_success TEXT, last_attempt TEXT, error TEXT);
                CREATE TABLE IF NOT EXISTS schedules(
                    source TEXT PRIMARY KEY REFERENCES sources, interval_seconds INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS collector_runs(
                    name TEXT PRIMARY KEY, observed_at TEXT NOT NULL, result TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS bili_evidence_jobs(
                    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    next_at REAL, work TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS bili_evidence_due ON bili_evidence_jobs(next_at);
                CREATE TABLE IF NOT EXISTS research_jobs(
                    id TEXT PRIMARY KEY, plan TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL,
                    monitor TEXT, seeded INTEGER NOT NULL DEFAULT 0, detail_planned INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS research_tasks(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL REFERENCES research_jobs,
                    platform TEXT NOT NULL, kind TEXT NOT NULL, facet TEXT NOT NULL, spec TEXT NOT NULL,
                    priority INTEGER NOT NULL, due REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0, lease TEXT, result TEXT,
                    UNIQUE(job,platform,kind,facet,spec));
                CREATE INDEX IF NOT EXISTS research_due ON research_tasks(status,due,priority);
                CREATE TABLE IF NOT EXISTS research_leads(
                    job TEXT NOT NULL REFERENCES research_jobs, ref TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(job,ref));
                CREATE TABLE IF NOT EXISTS research_monitors(
                    id TEXT PRIMARY KEY, plan TEXT NOT NULL, interval INTEGER NOT NULL,
                    next_at REAL NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS research_monitor_seen(
                    monitor TEXT NOT NULL REFERENCES research_monitors, lane TEXT NOT NULL, ref TEXT NOT NULL,
                    signature TEXT NOT NULL, PRIMARY KEY(monitor,lane,ref));
                CREATE INDEX IF NOT EXISTS research_monitor_refs ON research_monitor_seen(monitor,ref,signature);
                CREATE TABLE IF NOT EXISTS research_monitor_lanes(
                    monitor TEXT NOT NULL REFERENCES research_monitors, lane TEXT NOT NULL, newest REAL,
                    PRIMARY KEY(monitor,lane));
                CREATE TABLE IF NOT EXISTS research_monitor_events(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, monitor TEXT NOT NULL REFERENCES research_monitors,
                    job TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS research_monitor_events_page ON research_monitor_events(monitor,seq);
                CREATE TABLE IF NOT EXISTS research_source_guard(
                    platform TEXT PRIMARY KEY, blocked_until REAL NOT NULL, reason TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS research_samples(
                    key TEXT PRIMARY KEY, expires REAL NOT NULL, result TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS research_sample_expiration ON research_samples(expires);
                CREATE TABLE IF NOT EXISTS items(
                    ref TEXT PRIMARY KEY, source TEXT NOT NULL REFERENCES sources,
                    native_id TEXT NOT NULL, withdrawn INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(source,native_id));
                CREATE TABLE IF NOT EXISTS revisions(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL REFERENCES items,
                    observed_at TEXT NOT NULL, author_id TEXT, title_key TEXT NOT NULL,
                    data TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS revisions_item ON revisions(ref,seq);
                CREATE TABLE IF NOT EXISTS evidence(
                    seq INTEGER NOT NULL REFERENCES revisions ON DELETE CASCADE, section TEXT NOT NULL,
                    pos INTEGER NOT NULL, search_key TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY (seq,section,pos));
                CREATE TABLE IF NOT EXISTS watches(
                    id TEXT PRIMARY KEY, source TEXT NOT NULL, author_id TEXT, keyword TEXT,
                    sections TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, watch TEXT NOT NULL REFERENCES watches,
                    ref TEXT NOT NULL REFERENCES items, revision INTEGER REFERENCES revisions ON DELETE CASCADE,
                    kind TEXT NOT NULL, observed_at TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS events_watch ON events(watch,seq);
            """
MIGRATIONS = (
    SCHEMA_V1,
    """
    ALTER TABLE research_jobs ADD COLUMN started REAL;
    UPDATE research_jobs SET started=created WHERE state='queued' AND EXISTS (
        SELECT 1 FROM research_tasks t WHERE t.job=research_jobs.id AND (t.attempts>0 OR t.status='running'));
    ALTER TABLE research_monitors ADD COLUMN last_run_at REAL;
    ALTER TABLE research_monitors ADD COLUMN last_attempt_at REAL;
    ALTER TABLE research_monitors ADD COLUMN last_success_at REAL;
    ALTER TABLE research_monitors ADD COLUMN last_outcome TEXT;
    CREATE INDEX IF NOT EXISTS research_jobs_monitor_state ON research_jobs(monitor,state);
    CREATE INDEX IF NOT EXISTS research_tasks_job_status ON research_tasks(job,status);
    CREATE INDEX IF NOT EXISTS research_leads_ref ON research_leads(ref);
    CREATE INDEX IF NOT EXISTS research_monitor_events_job ON research_monitor_events(job);
    CREATE INDEX IF NOT EXISTS watch_events_revision ON events(revision);
    """,
    tagging.SCHEMA,
    "CREATE INDEX IF NOT EXISTS revisions_observation_time ON revisions(observed_at,seq);",
    """
    ALTER TABLE sources ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'social_ugc'
        CHECK(source_kind IN ('social_ugc','official_blog','vendor_blog','news','release_feed','web_reference'));
    UPDATE sources SET source_kind='release_feed' WHERE source LIKE 'github-%';
    UPDATE sources SET source_kind='web_reference' WHERE source_kind='social_ugc' AND source NOT LIKE 'reddit-%'
        AND EXISTS (SELECT 1 FROM items i JOIN revisions r USING(ref) WHERE i.source=sources.source
            AND (json_extract(r.data,'$.coverage.body.reason') LIKE 'feed text only%'
                 OR json_extract(r.data,'$.coverage.body.reason')='caller-supplied excerpt, not independently fetched'));
    """,
)


class Store:
    def __init__(self, path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Initialized databases only need a WAL snapshot. This works while
        # another process holds a write transaction.
        with self.connect(begin=False,timeout=20) as db:
            version = self._schema_version(db)
            if version < len(MIGRATIONS) and db.execute("PRAGMA journal_mode").fetchone()[0]!="wal":
                deadline=time.monotonic()+20
                while True:
                    try:
                        db.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError as exc:
                        if getattr(exc,"sqlite_errorcode",None) not in (5,6) and "locked" not in str(exc):
                            raise
                        if time.monotonic()>=deadline:
                            raise
                        time.sleep(.05)
        if version < len(MIGRATIONS):
            with self.connect(write=True,timeout=20) as db:
                version = self._schema_version(db)
                for i, script in enumerate(MIGRATIONS[version:], version+1):
                    # executescript commits an open transaction implicitly.
                    for statement in script.split(";"):
                        if statement.strip():
                            db.execute(statement)
                    db.execute(f"PRAGMA user_version={i}")
                db.execute("INSERT OR IGNORE INTO meta VALUES ('cursor_key',?)", (secrets.token_hex(32),))
        with self.connect() as db:
            row=db.execute("SELECT value FROM meta WHERE key='cursor_key'").fetchone()
            if not row:
                raise sqlite3.DatabaseError("missing database cursor key")
            self.key=bytes.fromhex(row[0])

    @staticmethod
    def _schema_version(db):
        version=db.execute("PRAGMA user_version").fetchone()[0]
        if version>len(MIGRATIONS):
            raise sqlite3.DatabaseError("database requires a newer Media Watch version")
        return version

    @contextmanager
    def connect(self, *, write=False, begin=True, timeout=10):
        conn = sqlite3.connect(self.path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        conn.create_function("metric_match",2,metric_match,deterministic=True)
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            elif begin:
                conn.execute("BEGIN")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def cursor(self, *fields):
        raw = dump(fields).encode()
        return base64.urlsafe_b64encode(hmac.digest(self.key, raw, "sha256") + raw).decode()

    def decode(self, token, scope):
        try:
            if len(token) > 8192:
                raise ValueError
            data = base64.b64decode(token, altchars=b"-_", validate=True)
            sig, raw = data[:32], data[32:]
            if not hmac.compare_digest(sig, hmac.digest(self.key, raw, "sha256")):
                raise ValueError
            fields = json.loads(raw)
            if fields[0] != scope:
                raise ValueError
            return fields[1:]
        except (ValueError, IndexError, TypeError):
            raise ValueError("invalid cursor for this request") from None

    @staticmethod
    def matches(watch, item):
        if item is None or (watch["author_id"] and watch["author_id"] != item.author_id):
            return False
        query = watch["keyword"]
        if not query:
            return True
        sections = json.loads(watch["sections"])
        return (("body" in sections or "title" in sections) and query in fold(item.title)) or any(
            (metric_match(fold(row.text).strip(),query) if name=="metrics" else query in fold(row.text))
            for name in sections for row in item.sections.get(name, ())
        )

    def ingest(self, batch: Batch, *, expected=None, update_source_health=True, candidate_limit=0, metadata_only=False, query=None, source_kind=None):
        timestamp = now()
        changed = withdrawn = unchanged = 0
        candidates=[]
        indexed_candidate_count=0

        def candidate(inc, ref, seq, observed_at):
            nonlocal indexed_candidate_count
            if not candidate_limit:
                return
            indexed_candidate_count+=1
            if len(candidates)<candidate_limit:
                metadata=inc.model_dump(include={"id","title","url","author_id","author_name","published_at","edited_at","duration_s"})
                rows=inc.sections.get("body",[])
                candidates.append({**self.summary({"ref":ref,"source":batch.source,"seq":seq,
                                                     "observed_at":observed_at},metadata),
                                   "body_preview":rows[0].text[:240] if rows else None})
        with self.connect(write=True) as db:
            if expected is not None:
                ref,seq=expected
                latest=db.execute("SELECT max(seq) FROM revisions WHERE ref=?",(ref,)).fetchone()[0]
                if latest!=seq:
                    raise ValueError("item changed during enrichment; retry the import")
            if update_source_health:
                db.execute("""INSERT INTO sources(source,last_success,last_attempt,source_kind) VALUES (?,?,?,coalesce(?,'social_ugc'))
                          ON CONFLICT(source) DO UPDATE SET last_success=excluded.last_success,
                          last_attempt=excluded.last_attempt,error=NULL,
                          source_kind=coalesce(?,sources.source_kind)""",
                       (batch.source, timestamp, timestamp, source_kind, source_kind))
            watches = db.execute("SELECT * FROM watches WHERE enabled=1 AND source=?", (batch.source,)).fetchall()
            for inc in batch.items:
                ref = hashlib.sha256(dump([batch.source, inc.id]).encode()).hexdigest()
                item_state = db.execute("SELECT withdrawn FROM items WHERE ref=?", (ref,)).fetchone()
                if item_state and item_state["withdrawn"]:
                    unchanged += 1
                    continue
                db.execute("INSERT OR IGNORE INTO items(ref,source,native_id) VALUES (?,?,?)", (ref,batch.source,inc.id))
                for phrase in dict.fromkeys(batch.query_provenance.get(inc.id,[]) if query is None else (query,)):
                    db.execute("""INSERT INTO item_queries VALUES(?,?,?,?,?)
                        ON CONFLICT(ref,query_key) DO UPDATE SET last_seen=excluded.last_seen""",
                        (ref,fold(phrase.strip()),phrase.strip(),timestamp,timestamp))
                old = db.execute("SELECT * FROM revisions WHERE ref=? ORDER BY seq DESC LIMIT 1", (ref,)).fetchone()
                if old:
                    old_sections = self.evidence_map(db, old["seq"])
                    prev = Item.model_validate({**json.loads(old["data"]), "sections": old_sections})
                else:
                    prev = None
                doc = inc.model_dump(mode="json", exclude_unset=True)
                if prev:
                    full = prev.model_dump(mode="json")
                    if metadata_only:
                        # A search snippet must not replace any stronger section or a known identity.
                        for key in ("title","url","author_id","author_name","published_at","edited_at","duration_s"):
                            if full.get(key):
                                doc.pop(key,None)
                        for name, spec in full["coverage"].items():
                            if full["sections"].get(name) or spec["state"] in {"complete","unavailable","not_applicable"}:
                                doc.get("sections",{}).pop(name,None)
                                doc.get("coverage",{}).pop(name,None)
                    coverage_update = dict(doc.get("coverage", {}))
                    for name, spec in doc.get("coverage", {}).items():
                        if name not in doc.get("sections", {}) and full["sections"].get(name) and (
                                spec["state"] in {"unknown","pending","failed"}):
                            # A repeat discovery can still advertise "transcript pending"
                            # after that asset has been enriched. Don't downgrade it.
                            coverage_update.pop(name)
                        elif name not in doc.get("sections", {}) and spec["state"] in {"not_applicable","unavailable"}:
                            doc.setdefault("sections", {})[name] = []
                    # Incoming sections replace that section's current window; others remain readable.
                    doc = {**full, **doc,
                           "sections": {**full["sections"], **doc.get("sections", {})},
                           "coverage": {**full["coverage"], **coverage_update}}
                    for name in ("comments","danmaku"):
                        if name not in inc.sections or inc.coverage[name].state!="sampled":
                            continue
                        rows={row["id"]:row for row in full["sections"].get(name,[])}
                        rows.update({row["id"]:row for row in doc["sections"][name]})
                        doc["sections"][name]=list(rows.values())
                        if rows and len(rows)>len(inc.sections[name]):
                            doc["coverage"][name]["selection"]="union_of_observed_samples"
                    if ("attachments" in inc.sections and inc.coverage["attachments"].state=="sampled"):
                        rows={row["id"]:row for row in doc["sections"]["attachments"]}
                        for row in full["sections"].get("attachments",[]):
                            if (isinstance(row.get("value"),dict) and row["value"].get("sha256")
                                    and row["value"].get("local_path")):
                                rows.setdefault(row["id"],row)
                        doc["sections"]["attachments"]=list(rows.values())
                        if len(rows)>len(inc.sections["attachments"]):
                            doc["coverage"]["attachments"]["selection"]="includes_files_from_earlier_observations"
                current = Item.model_validate(doc)
                current.sections = {name: rows for name, rows in current.sections.items() if rows}
                if current == prev:
                    candidate(inc,ref,old["seq"],old["observed_at"])
                    unchanged += 1
                    continue
                if prev and prev.author_id and current.author_id != prev.author_id:
                    raise ValueError("an existing item cannot change its stable author ID")
                meta = current.model_dump(mode="json", exclude={"sections"})
                hash_value=tagging.content_hash(current.title,current.model_dump(mode="json",include={"sections"})["sections"])
                seq = db.execute("INSERT INTO revisions(ref,observed_at,author_id,title_key,data,content_hash) VALUES (?,?,?,?,?,?)",
                                 (ref,timestamp,current.author_id,fold(current.title),dump(meta),hash_value)).lastrowid
                db.executemany("INSERT INTO evidence VALUES(?,?,?,?,?)",
                    ((seq,name,pos,fold(e.text),dump(e.model_dump(mode="json",exclude_none=True)))
                     for name, rows in current.sections.items() for pos,e in enumerate(rows)))
                candidate(inc,ref,seq,timestamp)
                for w in watches:
                    was, is_match = self.matches(w, prev), self.matches(w, current)
                    if is_match or was:
                        # If this watch has already seen a match, do not label a later
                        # rematch as its first match. The ingest transaction serializes this check.
                        seen = was or db.execute(
                            "SELECT 1 FROM events WHERE watch=? AND ref=? AND kind IN ('new_post','first_match','updated','matched_again') LIMIT 1",
                            (w["id"],ref)).fetchone()
                        kind = ("new_post" if not prev else "matched_again" if seen else "first_match") if not was else (
                            "updated" if is_match else "no_longer_matches")
                        db.execute("INSERT INTO events(watch,ref,revision,kind,observed_at) VALUES (?,?,?,?,?)",
                                   (w["id"],ref,seq,kind,timestamp))
                changed += 1
            for native_id in set(batch.withdrawn_ids):
                ref = hashlib.sha256(dump([batch.source,native_id]).encode()).hexdigest()
                prior = db.execute("SELECT withdrawn FROM items WHERE ref=?", (ref,)).fetchone()
                if prior and prior["withdrawn"]:
                    continue
                affected = []
                old = db.execute("SELECT * FROM revisions WHERE ref=? ORDER BY seq DESC LIMIT 1",(ref,)).fetchone()
                if old:
                    previous = Item.model_validate({**json.loads(old["data"]), "sections": self.evidence_map(db,old["seq"])})
                    affected = [w["id"] for w in watches if self.matches(w,previous) or db.execute(
                        "SELECT 1 FROM events WHERE watch=? AND ref=? LIMIT 1",(w["id"],ref)).fetchone()]
                db.execute("INSERT INTO items VALUES(?,?,?,1) ON CONFLICT(ref) DO UPDATE SET withdrawn=1",
                           (ref,batch.source,native_id))
                db.execute("DELETE FROM revisions WHERE ref=?", (ref,))
                db.execute("DELETE FROM item_queries WHERE ref=?", (ref,))
                db.execute("DELETE FROM item_tags WHERE ref=?", (ref,))
                # Research material also embeds snippets and author information.
                # Remove just the samples that embed this item's material.
                db.execute('DELETE FROM research_leads WHERE ref=?',(ref,))
                db.execute('DELETE FROM research_monitor_seen WHERE ref=?',(ref,))
                db.execute("DELETE FROM research_monitor_events WHERE json_extract(payload,'$.item_ref')=?",(ref,))
                db.execute("""DELETE FROM research_samples WHERE json_extract(result,'$.item_ref')=? OR EXISTS (
                    SELECT 1 FROM json_each(research_samples.result,'$.items') AS item
                    WHERE json_extract(item.value,'$.item_ref')=?)""",(ref,ref))
                for watch in affected:
                    db.execute("INSERT INTO events(watch,ref,kind,observed_at) VALUES (?,?,?,?)",
                               (watch,ref,"withdrawn",timestamp))
                withdrawn += 1
        return {"status":"ok","source":batch.source,"changed":changed,"unchanged":unchanged,"withdrawn":withdrawn,
                **({"candidates":candidates,"indexed_candidate_count":indexed_candidate_count} if candidate_limit else {})}

    def enrich(self,source,native_id,transform):
        with self.connect() as db:
            target=db.execute("SELECT ref FROM items WHERE source=? AND native_id=? AND withdrawn=0",
                              (source,native_id)).fetchone()
            if not target:
                raise ValueError("item not found or withdrawn")
            ref=target["ref"]
            row,_=self.revision(db,ref,None)
            item=Item.model_validate({**json.loads(row["data"]),"sections":self.evidence_map(db,row["seq"])})
            seq=row["seq"]
        updated=transform(item)
        return self.ingest(Batch(source=source,items=[updated]),expected=(ref,seq),update_source_health=False)

    @staticmethod
    def evidence_map(db, revision):
        result = {}
        for row in db.execute("SELECT section,data FROM evidence WHERE seq=? ORDER BY section,pos",(revision,)):
            result.setdefault(row["section"],[]).append(json.loads(row["data"]))
        return result

    def register_schedule(self, source, interval_seconds, source_kind=None):
        with self.connect(write=True) as db:
            db.execute("""INSERT INTO sources(source,source_kind) VALUES (?,coalesce(?,'social_ugc'))
                          ON CONFLICT(source) DO UPDATE SET source_kind=coalesce(?,sources.source_kind)""",
                       (source,source_kind,source_kind))
            db.execute("""INSERT INTO schedules VALUES (?,?) ON CONFLICT(source)
                       DO UPDATE SET interval_seconds=excluded.interval_seconds""",(source,interval_seconds))

    def note_collection(self,name,result):
        with self.connect(write=True) as db:
            db.execute("""INSERT INTO collector_runs VALUES (?,?,?) ON CONFLICT(name)
                        DO UPDATE SET observed_at=excluded.observed_at,result=excluded.result""",
                       (name,now(),dump(result)))

    def collections(self):
        with self.connect() as db:
            return {r["name"]:{"checked_at":r["observed_at"],**json.loads(r["result"])}
                    for r in db.execute("SELECT * FROM collector_runs")}

    def failed(self, source, reason):
        with self.connect(write=True) as db:
            db.execute("""INSERT INTO sources(source,last_attempt,error) VALUES (?,?,?)
                ON CONFLICT(source) DO UPDATE SET last_attempt=excluded.last_attempt,error=excluded.error""",
                (source,now(),reason))

    def sources(self, db=None, allowed=None):
        if db is None:
            with self.connect() as conn:
                return self.sources(conn, allowed)
        rows = db.execute("""SELECT s.*,p.interval_seconds,
                         EXISTS(SELECT 1 FROM items i WHERE i.source=s.source) AS has_items FROM sources s
                          LEFT JOIN schedules p USING(source) ORDER BY source""").fetchall()
        result=[]
        for row in rows:
            if allowed is not None and row["source"] not in allowed:
                continue
            age=(datetime.now(timezone.utc)-datetime.fromisoformat(row["last_success"])).total_seconds() if row["last_success"] else None
            stale=bool(row["interval_seconds"] and age is not None and age>max(2*row["interval_seconds"],60))
            state="failed" if row["error"] else "pending" if age is None else "stale" if stale else "ok"
            result.append({**dict(row),"has_items":bool(row["has_items"]),"status":state,"scope":"ingested_records_only",
                           "seconds_since_success":max(0,int(age)) if age is not None else None})
        return result

    def search(self, query, sources, sections, author_id, limit, cursor, *, alternatives=(), exclude=(), published_after=None, published_before=None, sort="recent", match="auto", tags=None, include_non_social=False):
        if match not in ("auto","phrase","tokens","loose_tokens"):
            raise ValueError("invalid match mode")
        if match=="auto":
            kwargs=dict(alternatives=alternatives,exclude=exclude,published_after=published_after,
                        published_before=published_before,sort=sort,tags=tags,include_non_social=include_non_social)
            try:
                phrase=self.search(query,sources,sections,author_id,limit,cursor,match="phrase",**kwargs)
            except ValueError:
                if not cursor:
                    raise
                phrase=None
            if phrase and (phrase["items"] or len(search_tokens(query))<=1 or cursor):
                return phrase
            try:
                fallback=self.search(query,sources,sections,author_id,limit,cursor,match="tokens",**kwargs)
            except ValueError:
                if not cursor:
                    raise
                fallback=None
            if fallback and (fallback['items'] or cursor):
                fallback["match_mode"]="tokens_fallback"
                return fallback
            loose=self.search(query,sources,sections,author_id,limit,cursor,match="loose_tokens",**kwargs)
            loose['match_mode']='loose_tokens_fallback'
            loose['match_warning']='Chinese runs accept any bigram; review relevance and full evidence.'
            return loose
        match_mode=match
        query = fold(query.strip())
        if not query:
            raise ValueError("query must contain non-whitespace text")
        if published_after and published_before and published_after>=published_before:
            raise ValueError("published_after must precede published_before")
        published_after=published_after.isoformat() if published_after else None
        published_before=published_before.isoformat() if published_before else None
        phrases=list(dict.fromkeys([query,*(fold(v.strip()) for v in alternatives if v.strip())]))
        groups=[search_token_groups(t) if match=="loose_tokens" else
                [[word] for word in search_tokens(t)] if match=="tokens" else [[t]] for t in phrases]
        groups=[g for g in groups if g]
        if not groups:
            raise ValueError("query must contain searchable text")
        terms=list(dict.fromkeys(term for group in groups for choices in group for term in choices))
        if len(terms)>100:
            raise ValueError("too many search tokens; shorten the query or alternatives")
        excluded=list(dict.fromkeys(fold(v.strip()) for v in exclude if v.strip()))
        if sort not in ("recent","oldest","relevance"):
            raise ValueError("invalid search sort")
        scope_groups=(terms if match=="phrase" else
                      [[choices[0] for choices in group] for group in groups] if match=="tokens" else groups)
        scope = dump(["search",scope_groups,excluded,sources,sections,author_id,published_after,published_before,sort,
                      include_non_social,*([tags.model_dump(exclude_none=True)] if tags else [])])
        with self.connect() as db:
            max_seq = db.execute("SELECT coalesce(max(seq),0) FROM revisions").fetchone()[0]
            ceiling, before, last_score = self.decode(cursor,scope) if cursor else (max_seq,None,None)
            args = []
            extra = ""
            if sources:
                extra += " AND i.source IN (" + ",".join("?" for _ in sources) + ")"
                args.extend(sources)
            elif not include_non_social:
                extra += " AND i.source IN (SELECT source FROM sources WHERE source_kind='social_ugc')"
            if author_id:
                extra += " AND r.author_id=?"
                args.append(author_id)
            for bound,op in ((published_after,">="),(published_before,"<")):
                if bound:
                    extra+=f" AND julianday(json_extract(r.data,'$.published_at')){op}julianday(?)"
                    args.append(bound)
            if tags:
                for key,value in tags.model_dump(exclude_none=True,exclude={"rubric"}).items():
                    extra+=""" AND (SELECT t.value FROM item_tags t
                        WHERE t.ref=i.ref AND t.rubric=? AND t.name=? AND t.active=1
                            AND (t.origin='human' OR t.content_hash=r.content_hash)
                        ORDER BY (t.origin='human') DESC,t.id DESC LIMIT 1)=?"""
                    args.extend([tags.rubric,key,dump(value)])
            section_marks=",".join("?" for _ in sections)
            include_title="title" in sections or "body" in sections
            evidence_match="CASE WHEN e.section='metrics' THEN metric_match(trim(e.search_key),?) ELSE instr(e.search_key,?)>0 END"
            def predicate(words):
                clauses,params=[],[]
                for term in words:
                    if include_title:
                        clauses.append("instr(r.title_key,?)>0")
                        params.append(term)
                    clauses.append(f"EXISTS (SELECT 1 FROM evidence e WHERE e.seq=r.seq AND e.section IN ({section_marks}) AND ({evidence_match}))")
                    params.extend([*sections,term,term])
                return "("+" OR ".join(clauses)+")",params

            group_clauses=[]
            for group in groups:
                token_clauses=[]
                for choices in group:
                    clause,params=predicate(choices)
                    token_clauses.append(clause)
                    args.extend(params)
                group_clauses.append("("+" AND ".join(token_clauses)+")")
            extra+=" AND ("+" OR ".join(group_clauses)+")"
            if excluded:
                clause,params=predicate(excluded)
                extra+=" AND NOT "+clause
                args.extend(params)
            criteria,score_args=[],[]
            if sort=="relevance":
                for idx,term in enumerate(terms):
                    boost=2 if idx==0 else 1
                    if include_title:
                        criteria.append(f"(CASE WHEN r.title_key=? THEN {8*boost} WHEN instr(r.title_key,?)>0 THEN {5*boost} ELSE 0 END)")
                        score_args.extend([term,term])
                    criteria.append(f"""coalesce((SELECT max(CASE WHEN e.section IN ('body','transcript') THEN {3*boost}
                        WHEN e.section='metrics' THEN 1 ELSE {2*boost} END) FROM evidence e
                        WHERE e.seq=r.seq AND e.section IN ({section_marks}) AND ({evidence_match})),0)""")
                    score_args.extend([*sections,term,term])
            score=" + ".join(criteria) or "0"
            sql = """WITH latest AS (SELECT ref,max(seq) AS seq FROM revisions WHERE seq<=? GROUP BY ref)
                  SELECT * FROM (SELECT i.ref,i.source,r.*, """+score+""" AS relevance_score
                  FROM latest l JOIN revisions r ON r.seq=l.seq
                  JOIN items i ON i.ref=l.ref WHERE i.withdrawn=0"""+extra+")"
            keyset, page_args="",[]
            if before is not None:
                if sort=="relevance":
                    keyset=" WHERE (relevance_score<? OR (relevance_score=? AND seq<?))"
                    page_args=[last_score,last_score,before]
                else:
                    keyset=" WHERE seq"+(">" if sort=="oldest" else "<")+"?"
                    page_args=[before]
            order={"recent":"seq DESC","oldest":"seq ASC","relevance":"relevance_score DESC,seq DESC"}[sort]
            rows = db.execute(sql+keyset+" ORDER BY "+order+" LIMIT ?",[ceiling,*score_args,*args,*page_args,limit+1]).fetchall()
            items=[]
            for row in rows[:limit]:
                doc=json.loads(row["data"])
                hits=[]
                for section in sections:
                    if section=="title":
                        continue
                    match_sql="metric_match(trim(search_key),?)" if section=="metrics" else "instr(search_key,?)>0"
                    term_clause=" OR ".join(match_sql for _ in terms)
                    for evidence in db.execute(f"""SELECT data,search_key FROM evidence WHERE seq=? AND section=?
                                  AND ({term_clause}) ORDER BY pos LIMIT 3""",(row["seq"],section,*terms)):
                        match=json.loads(evidence["data"])
                        term=next(t for t in terms if (metric_match(evidence["search_key"].strip(),t)
                                  if section=="metrics" else t in evidence["search_key"]))
                        excerpt = self.excerpt(match["text"],term)
                        hits.append({"section":section,"evidence_id":match["id"],"excerpt":excerpt,
                                     "match_term":term,"terms_matched":[t for t in terms if (metric_match(evidence["search_key"].strip(),t)
                                         if section=="metrics" else t in evidence["search_key"])],"origin":match["origin"],
                                     **{k:match[k] for k in ("start_ms","end_ms","image_number","asset_id") if k in match}})
                title_term=next((term for term in terms if term in fold(doc["title"])),None)
                if include_title and title_term:
                    hits.insert(0,{"section":"title","evidence_id":"title","origin":"source","match_term":title_term,
                                   "terms_matched":[t for t in terms if t in fold(doc["title"])],"excerpt":self.excerpt(doc["title"],title_term)})
                items.append({**self.summary(row,doc),"matches":hits,
                              **({"relevance_score":row["relevance_score"]} if sort=="relevance" else {})})
            health = {r["source"]: r for r in self.sources(db,sources or None)}
            coverage = [health.get(x,{"source":x,"status":"unknown","scope":"ingested_records_only"}) for x in sources] if sources else list(health.values())
            return {"status":"partial" if any(x["status"]!="ok" for x in coverage) else "ok",
                    "index_empty":not health and not coverage,
                    "scope":"index","items":items,"coverage":coverage,"matched_terms":terms,"excluded_terms":excluded,"sort":sort,
                    "match_mode":match_mode,"effective_terms":terms,
                    "preview_limit_per_section":3,
                    "next_cursor":self.cursor(scope,ceiling,rows[limit-1]["seq"],rows[limit-1]["relevance_score"]) if len(rows)>limit else None}

    @staticmethod
    def excerpt(text, query):
        pos=fold(text).find(query)
        left=max(0,pos-70)
        return ("…" if left else "")+text[left:left+240]+("…" if left+240<len(text) else "")

    @staticmethod
    def summary(row,doc):
        return {"item_ref":row["ref"],"source":row["source"],"native_id":doc["id"],"snapshot_ref":row["seq"],
                "observed_at":row["observed_at"],**{k:doc.get(k) for k in (
                    "title","url","author_id","author_name","published_at","edited_at","duration_s")}}

    @staticmethod
    def revision(db, ref, snapshot):
        target = db.execute("SELECT * FROM items WHERE ref=?",(ref,)).fetchone()
        if not target:
            return None,"not_found"
        if target["withdrawn"]:
            return None,"withdrawn"
        row=db.execute("""SELECT r.*,i.source FROM revisions r JOIN items i USING(ref) WHERE r.ref=?
                          AND (? IS NULL OR r.seq=?) ORDER BY r.seq DESC LIMIT 1""",
                       (ref,snapshot,snapshot)).fetchone()
        return row,"ok" if row else "snapshot_unavailable"

    def item(self, ref, snapshot):
        with self.connect() as db:
            row,status=self.revision(db,ref,snapshot)
            if not row:
                return {"status":status,"item_ref":ref}
            doc=json.loads(row["data"])
            counts=dict(db.execute("SELECT section,count(*) FROM evidence WHERE seq=? GROUP BY section",(row["seq"],)).fetchall())
            states=[x[0] for x in db.execute("""SELECT DISTINCT CASE
                WHEN json_extract(data,'$.origin')='asr' THEN CASE
                  WHEN json_extract(data,'$.value.transcription_source')='server_asr'
                    OR json_extract(data,'$.value.engine')='whisper' THEN 'server_asr' ELSE 'external_asr' END
                WHEN json_extract(data,'$.origin')='caption' THEN CASE
                  WHEN json_extract(data,'$.value.transcription_source')='platform_caption' THEN 'platform_caption'
                  ELSE 'imported_caption' END
                ELSE 'translation' END AS state FROM evidence
                WHERE seq=? AND section='transcript' ORDER BY state""",(row["seq"],))]
            transcript = doc["coverage"].get("transcript", {})
            unavailable = transcript.get("state") in {"unavailable","failed"}
            if not states and not unavailable:
                unavailable = db.execute("""SELECT 1 FROM evidence WHERE seq=? AND section='attachments'
                    AND json_extract(data,'$.value.playback') IN ('mse_blob','prohibited') LIMIT 1""",
                    (row["seq"],)).fetchone() is not None
            return {"status":"ok",**self.summary(row,doc),
                "transcription_state":states[0] if len(states)==1 else "mixed" if states else "unavailable" if unavailable else "none",
                "transcription_sources":states,"coverage":{"title":{
                "state":"complete" if doc["title"] else "unknown","deliverable_count":int(bool(doc["title"]))},
                **{section:{**doc["coverage"].get(section,{"state":"unknown"}),
                         "deliverable_count":counts.get(section,0)} for section in SECTIONS}}}

    def page(self,ref,section,snapshot,limit,cursor,evidence_id=None):
        if evidence_id is not None and (cursor is not None or section=="revisions"):
            raise ValueError("exact evidence uses an evidence section and no cursor")
        scope=dump(["evidence",ref,section])
        with self.connect() as db:
            pos=-1
            if cursor:
                previous_snapshot,pos=self.decode(cursor,scope)
                if snapshot is not None and snapshot != previous_snapshot:
                    raise ValueError("cursor does not match snapshot")
                snapshot=previous_snapshot
            row,status=self.revision(db,ref,snapshot)
            if not row:
                return {"status":status,"reason":status,"item_ref":ref}
            seq=row["seq"]
            coverage=None
            if section=="title":
                title=json.loads(row["data"])["title"]
                entries=[{"id":"title","origin":"source","text":title}] if title else []
                coverage={"state":"complete" if entries else "unknown","deliverable_count":len(entries),
                          "reason":"retained source title" if entries else "no title recorded for this snapshot"}
                if evidence_id is not None and evidence_id!="title":
                    entries=[]
                return {"status":("not_found" if evidence_id is not None and not entries else
                                  "ok" if title else "partial"),
                        "reason":"evidence_id_not_in_snapshot" if evidence_id is not None and not entries else coverage["reason"],
                        "item_ref":ref,"snapshot_ref":seq,"section":section,"coverage":coverage,
                        "items":entries,"next_cursor":None}
            if section!="revisions":
                count=db.execute("SELECT count(*) FROM evidence WHERE seq=? AND section=?",(seq,section)).fetchone()[0]
                coverage={**json.loads(row["data"])["coverage"].get(section,{"state":"unknown"}),"deliverable_count":count}
                if not coverage.get("reason"):
                    coverage["reason"]={
                        "complete":"complete within the recorded source scope",
                        "sampled":"only a sample is available; full source coverage was not established",
                        "pending":"this section has not been processed",
                        "unavailable":"the source did not make this section available",
                        "not_applicable":"this section does not apply to the recorded source",
                        "failed":"collection or processing for this section failed",
                        "unknown":"the snapshot does not establish coverage for this section",
                    }[coverage["state"]]
            if evidence_id is not None:
                wanted=db.execute("SELECT data FROM evidence WHERE seq=? AND section=? AND json_extract(data,'$.id')=?",
                                  (seq,section,evidence_id)).fetchone()
                return {"status":"ok" if wanted else "not_found","item_ref":ref,
                        "snapshot_ref":seq,"section":section,
                        "coverage":coverage,"reason":coverage["reason"] if wanted else "evidence_id_not_in_snapshot",
                        "items":[json.loads(wanted["data"])] if wanted else [],"next_cursor":None}
            if section == "revisions":
                revisions=db.execute("""SELECT seq,observed_at FROM revisions WHERE ref=? AND seq<=?
                                     AND seq>? ORDER BY seq LIMIT ?""",(ref,seq,pos,limit+1)).fetchall()
                rows=[(r["seq"],{"snapshot_ref":r["seq"],"observed_at":r["observed_at"]}) for r in revisions]
                coverage={"state":"complete","scope":"retained_revisions","reason":"retained revision history"}
            else:
                rows=[(r["pos"],json.loads(r["data"])) for r in db.execute(
                    """SELECT pos,data FROM evidence WHERE seq=? AND section=? AND pos>? ORDER BY pos LIMIT ?""",
                    (seq,section,pos,limit+1))]
            return {"status":"ok" if coverage["state"] in {"complete","not_applicable"} else "partial",
                    "item_ref":ref,"snapshot_ref":seq,"section":section,"coverage":coverage,"reason":coverage["reason"],
                    "items":[data for _,data in rows[:limit]],
                    "next_cursor":self.cursor(scope,seq,rows[limit-1][0]) if len(rows)>limit else None}

    def discussion(self,ref, snapshot,limit,cursor,*,author_id=None,creator_only=False):
        scope='discussion:'+dump([ref,author_id,creator_only])
        pos=-1
        if cursor:
            try:
                cursor_seq,pos=self.decode(cursor,scope)
                if snapshot is not None and snapshot!=cursor_seq:
                    raise ValueError
                snapshot=cursor_seq
            except (TypeError,ValueError):
                return {"status":"invalid_cursor"}
        with self.connect() as db:
            row,status=self.revision(db,ref,snapshot)
            if not row:
                return {"status":status,"item_ref":ref}
            where=""
            args=[row["seq"],pos]
            if author_id:
                where+=" AND json_extract(data,'$.author_id')=?"
                args.append(author_id)
            if creator_only:
                where+=" AND json_extract(data,'$.is_creator')=1"
            args.append(limit+1)
            found=db.execute("SELECT pos,data FROM evidence WHERE seq=? AND section='comments' AND pos>?"+
                             where+" ORDER BY pos LIMIT ?",args).fetchall()
            return {"status":"partial","item_ref":ref,"snapshot_ref":row["seq"],
                    "scope":"matching_comments_in_observed_sample_only",
                    "coverage":json.loads(row["data"])["coverage"].get("comments",{"state":"unknown"}),
                    "items":[json.loads(r["data"]) for r in found[:limit]],
                    "next_cursor":self.cursor(scope,row["seq"],found[limit-1]["pos"]) if len(found)>limit else None}

    def sampled_comments(self,source,author_id,keyword,limit,cursor):
        term=fold((keyword or "").strip())
        scope="sampled-comments:"+dump([source,author_id,term])
        with self.connect() as db:
            if cursor:
                try:
                    ceiling,seq,pos=self.decode(cursor,scope)
                except (TypeError,ValueError):
                    return {"status":"invalid_cursor"}
            else:
                ceiling=db.execute("SELECT coalesce(max(seq),0) FROM revisions").fetchone()[0]
                seq,pos=ceiling+1,0
            found=db.execute("""WITH chosen AS (SELECT i.ref,max(r.seq) seq FROM items i JOIN revisions r USING(ref)
                         WHERE i.source=? AND i.withdrawn=0 AND r.seq<=? GROUP BY i.ref)
                         SELECT c.ref,c.seq,e.pos,e.data,r.data AS post FROM chosen c JOIN evidence e ON e.seq=c.seq
                         JOIN revisions r ON r.seq=c.seq
                         WHERE e.section='comments' AND (c.seq<? OR (c.seq=? AND e.pos>?))
                         AND json_extract(e.data,'$.author_id')=? AND (?='' OR instr(e.search_key,?)>0)
                         ORDER BY c.seq DESC,e.pos ASC LIMIT ?""",
                (source,ceiling,seq,seq,pos,author_id,term,term,limit+1)).fetchall()
            return {"status":"partial","scope":"source_local_id_in_indexed_comment_samples_only","source":source,
                    "items":[{"item_ref":r["ref"],"snapshot_ref":r["seq"],"post_url":json.loads(r["post"])["url"],
                              "comment":json.loads(r["data"])} for r in found[:limit]],
                    "next_cursor":self.cursor(scope,ceiling,found[limit-1]["seq"],found[limit-1]["pos"])
                    if len(found)>limit else None}

    def create_watch(self,source,author_id,keyword,sections,*,all_items=False):
        keyword=(fold(keyword.strip()) or None) if keyword else None
        if all_items and (author_id or keyword):
            raise ValueError("choose all_items or provide a filter")
        if not all_items and not author_id and not keyword:
            raise ValueError("provide author_id or a keyword")
        ident=hashlib.sha256(dump([source,author_id,keyword,sections]).encode()).hexdigest()[:32]
        with self.connect(write=True) as db:
            if not db.execute("SELECT 1 FROM sources WHERE source=?",(source,)).fetchone():
                raise ValueError("unknown source; register it via local import or the poller first")
            db.execute("INSERT OR IGNORE INTO watches VALUES (?,?,?,?,?,1,?)",
                       (ident,source,author_id,keyword,dump(sections),now()))
        return {"watch_id":ident,"starts":"newly_observed_after_creation","coverage":"ingested_records_only"}

    def watches(self):
        with self.connect() as db:
            return {"watches":[{**dict(r),"sections":json.loads(r["sections"])} for r in db.execute(
                "SELECT * FROM watches ORDER BY created_at,id")]}

    def set_watch(self,ident,enabled):
        with self.connect(write=True) as db:
            n=db.execute("UPDATE watches SET enabled=? WHERE id=?",(int(enabled),ident)).rowcount
            return {"status":"ok" if n else "not_found","resumes_without_backfill":bool(n and enabled)}

    def delete_watch(self,ident):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM events WHERE watch=?",(ident,))
            deleted=db.execute("DELETE FROM watches WHERE id=?",(ident,)).rowcount
            return {"status":"deleted" if deleted else "not_found","watch_id":ident}

    def updates(self,ident,cursor,limit):
        from .maintenance import event_floor
        scope=dump(["updates",ident])
        [pos]=self.decode(cursor,scope) if cursor else [0]
        with self.connect() as db:
            watch=db.execute("SELECT * FROM watches WHERE id=?",(ident,)).fetchone()
            if not watch:
                return {"status":"not_found"}
            rows=db.execute("""SELECT e.*,r.data AS revision_data FROM events e
                            LEFT JOIN revisions r ON r.seq=e.revision
                            WHERE e.watch=? AND e.seq>? ORDER BY e.seq LIMIT ?""",(ident,pos,limit+1)).fetchall()
            items=[]
            for e in rows[:limit]:
                event={"kind":e["kind"],"item_ref":e["ref"],"snapshot_ref":e["revision"],"observed_at":e["observed_at"]}
                if e["revision_data"]:
                    d=json.loads(e["revision_data"])
                    event.update({k:d.get(k) for k in ("title","url","published_at","author_id","author_name")})
                items.append(event)
            health=self.sources(db,[watch["source"]])
            floor=event_floor(db,"watch",ident)
            return {"status":"partial" if not watch["enabled"] or any(x["status"]!="ok" for x in health) else "ok",
                    "scope":"ingested_records_only","watch_enabled":bool(watch["enabled"]),
                    "items":items,"has_more":len(rows)>limit,"coverage":health,"history_truncated":pos<floor,
                    "next_cursor":self.cursor(scope,rows[min(len(rows),limit)-1]["seq"] if rows else max(pos,floor))}
