"""Versioned agent assessments. Scoring happens outside the MCP server."""
from datetime import datetime, timezone
import hashlib
import json
import os
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, model_validator

from .models import Record

Ref = Annotated[str,Field(pattern=r"^[0-9a-f]{64}$")]
Rubric = Annotated[str,Field(pattern=r"^[A-Za-z0-9_.:-]{1,64}$")]
Level = Literal["low","medium","high"]
VALUE_FIELDS = ("relevance","value","story_cluster","novelty","actionability","authority","is_ad")
SCHEMA = """
ALTER TABLE revisions ADD COLUMN content_hash TEXT;
CREATE TABLE item_queries(
    ref TEXT NOT NULL REFERENCES items, query_key TEXT NOT NULL, query TEXT NOT NULL,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, PRIMARY KEY(ref,query_key));
CREATE TABLE item_tags(
    id INTEGER PRIMARY KEY, ref TEXT NOT NULL REFERENCES items,
    rubric TEXT NOT NULL, model TEXT NOT NULL, content_hash TEXT NOT NULL, origin TEXT NOT NULL,
    name TEXT NOT NULL, value TEXT NOT NULL, created_at TEXT NOT NULL, active INTEGER NOT NULL);
CREATE INDEX item_tags_current ON item_tags(ref,rubric,name,active,origin,content_hash);
CREATE TABLE tag_batches(
    id INTEGER PRIMARY KEY, day TEXT NOT NULL, ref TEXT NOT NULL REFERENCES items,
    rubric TEXT NOT NULL, model TEXT NOT NULL, content_hash TEXT NOT NULL);
CREATE INDEX tag_batches_day ON tag_batches(day);
"""


class Labels(Record):
    relevance: Level | None = None
    value: Level | None = None
    story_cluster: Annotated[str,Field(pattern=r"^[A-Za-z0-9_.:-]{1,96}$")] | None = None
    novelty: Literal["first_seen","follow_up","duplicate"] | None = None
    actionability: Level | None = None
    authority: Literal["firsthand","repost","unverified"] | None = None
    is_ad: bool | None = None


class Filter(Labels):
    rubric: Rubric
    @model_validator(mode="after")
    def nonempty(self):
        if all(getattr(self,k) is None for k in VALUE_FIELDS):
            raise ValueError("select at least one tag value")
        return self


class Assessment(Labels):
    item_ref: Ref
    content_hash: Ref
    origin: Literal["agent","human"] = "agent"

    @model_validator(mode="after")
    def complete(self):
        if self.origin=="agent" and (self.relevance is None or self.value is None):
            raise ValueError("agent assessments require independent relevance and value")
        if all(getattr(self,k) is None for k in VALUE_FIELDS):
            raise ValueError("at least one label is required")
        return self


def _dump(value):
    return json.dumps(value,ensure_ascii=False,separators=(",",":"),sort_keys=True,allow_nan=False)


def content_hash(title,sections):
    # Counts, retained paths and query provenance do not change the material
    # supplied for scoring. Changing substantive text invalidates agent tags.
    material=[title,[(k,[e["text"] for e in sections.get(k,[])])
                     for k in ("body","transcript","image_text","visual")]]
    return hashlib.sha256(_dump(material).encode()).hexdigest()


def _cap():
    try:
        return max(1,min(2000,int(os.getenv("MEDIA_WATCH_TAG_DAILY_LIMIT","200"))))
    except ValueError:
        return 200


def remaining(db):
    day=datetime.now(timezone.utc).date().isoformat()
    return day,max(0,_cap()-db.execute("SELECT count(*) FROM tag_batches WHERE day=?",(day,)).fetchone()[0])


def list_untagged(store,rubric,model,limit=20,before=None):
    with store.connect() as db:
        _,left=remaining(db)
        limit=min(limit,left)
        rows=db.execute("""WITH recent AS (SELECT ref,max(seq) AS seq FROM revisions GROUP BY ref)
            SELECT r.*,i.source FROM recent q JOIN revisions r USING(seq) JOIN items i ON i.ref=r.ref
            WHERE i.withdrawn=0 AND (? IS NULL OR r.seq<?) AND NOT EXISTS (
                SELECT 1 FROM item_tags t WHERE t.ref=i.ref AND t.rubric=? AND t.name='value'
                    AND t.active=1 AND t.origin='agent' AND t.model=? AND t.content_hash=r.content_hash)
            AND NOT (SELECT count(DISTINCT h.name) FROM item_tags h WHERE h.ref=i.ref AND h.rubric=?
                AND h.active=1 AND h.origin='human' AND h.name IN ('value','relevance'))=2
            ORDER BY r.seq DESC LIMIT ?""",(before,before,rubric,model,rubric,limit+1)).fetchall() if limit else []
        items=[]
        for r in rows[:limit]:
            doc=json.loads(r["data"])
            sections=store.evidence_map(db,r["seq"])
            h=r["content_hash"] or content_hash(doc["title"],sections)
            material={k:"\n".join(e["text"] for e in sections.get(k,[]))[:2400] for k in
                      ("body","transcript","image_text","visual") if sections.get(k)}
            items.append({**store.summary(r,doc),"content_hash":h,"evidence_sample":material,
                          "queries":[row[0] for row in db.execute("SELECT query FROM item_queries WHERE ref=? ORDER BY last_seen DESC,query LIMIT 20",(r["ref"],))]})
        return {"status":"ok","rubric":rubric,"model":model,"items":items,"daily_writes_remaining":left,
                "not_scored_by_server":True,"next_before":rows[limit-1]["seq"] if limit and len(rows)>limit else None}


def put_tags(store,rubric,model,assessments):
    written,results=0,[]
    with store.connect(write=True) as db:
        day,left=remaining(db)
        for entry in assessments:
            ref=entry.item_ref
            row,err=store.revision(db,ref,None)
            result={"item_ref":ref}
            if not row:
                results.append({**result,"status":err})
                continue
            actual=row["content_hash"]
            if not actual:
                actual=content_hash(json.loads(row["data"])["title"],store.evidence_map(db,row["seq"]))
                db.execute("UPDATE revisions SET content_hash=? WHERE seq=?",(actual,row["seq"]))
            if entry.content_hash!=actual:
                results.append({**result,"status":"stale_content","next_action":"export_again_and_reassess"})
                continue
            labels={k:getattr(entry,k) for k in VALUE_FIELDS if getattr(entry,k) is not None}
            if entry.origin=="agent":
                existing=db.execute("""SELECT name,value FROM item_tags WHERE ref=? AND rubric=? AND model=?
                    AND origin='agent' AND active=1 AND content_hash=?""",(ref,rubric,model,actual))
                old={r["name"]:json.loads(r["value"]) for r in existing}
                if old:
                    results.append({**result,"status":"unchanged" if old==labels else "already_scored",
                                    "next_action":None if old==labels else "retag_before_replacing_scores"})
                    continue
                if not left:
                    results.append({**result,"status":"daily_tag_limit"})
                    continue
                left-=1
                db.execute("INSERT INTO tag_batches(day,ref,rubric,model,content_hash) VALUES(?,?,?,?,?)",
                           (day,ref,rubric,model,actual))
            from .store import now
            if entry.origin=="agent":
                db.execute("UPDATE item_tags SET active=0 WHERE ref=? AND rubric=? AND origin='agent' AND active=1",
                           (ref,rubric))
            for name,value in labels.items():
                db.execute("UPDATE item_tags SET active=0 WHERE ref=? AND rubric=? AND origin=? AND name=? AND active=1",
                           (ref,rubric,entry.origin,name))
                db.execute("""INSERT INTO item_tags(ref,rubric,model,content_hash,origin,name,value,created_at,active)
                              VALUES(?,?,?,?,?,?,?,?,1)""",
                           (ref,rubric,model if entry.origin=="agent" else "human",actual,entry.origin,name,_dump(value),now()))
            written+=1
            results.append({**result,"status":"written"})
    return {"status":"ok" if written or all(r["status"]=="unchanged" for r in results) else "partial",
            "written":written,"daily_writes_remaining":left,"results":results}


def backfill(store,rubric,model,limit,before,raw=None):
    name=TypeAdapter(Rubric)
    rubric,model=name.validate_python(rubric),name.validate_python(model)
    if raw is None:
        if before is not None and before < 1:
            raise ValueError("before must be positive")
        return list_untagged(store,rubric,model,limit,before)
    batch=TypeAdapter(Annotated[list[Assessment],Field(min_length=1,max_length=20)]).validate_json(raw)
    if any(entry.origin!="agent" for entry in batch):
        return {"status":"invalid","reason":"human_tags_require_tag_human"}
    return put_tags(store,rubric,model,batch)


def effective(db,ref,rubric,hash_value):
    rows=db.execute("""SELECT id,name,value,origin,model,content_hash,created_at FROM item_tags
        WHERE ref=? AND rubric=? AND active=1 AND (origin='human' OR content_hash=?)
        ORDER BY (origin='human') DESC,id DESC""",(ref,rubric,hash_value))
    out={}
    for row in rows:
        tag=dict(row)
        tag["value"]=json.loads(tag["value"])
        out.setdefault(tag["name"],tag)
    return out


def list_tags(store,item_ref,rubric,history=False,before=None):
    with store.connect() as db:
        row,err=store.revision(db,item_ref,None)
        if not row:
            return {"status":err,"item_ref":item_ref}
        qs=db.execute("SELECT query,first_seen,last_seen FROM item_queries WHERE ref=? ORDER BY last_seen DESC,query LIMIT 101",
                      (item_ref,)).fetchall()
        tags=effective(db,item_ref,rubric,row["content_hash"])
        history_rows=db.execute("""SELECT * FROM item_tags WHERE ref=? AND rubric=? AND (? IS NULL OR id<?)
            ORDER BY id DESC LIMIT 101""",(item_ref,rubric,before,before)).fetchall() if history else []
        return {"status":"ok","item_ref":item_ref,"rubric":rubric,"content_hash":row["content_hash"],
                "facts":{k:json.loads(row["data"]).get(k) for k in ("published_at","duration_s")},
                "queries":[dict(q) for q in qs[:100]],"queries_truncated":len(qs)>100,
                "tags":tags,"history":[{**dict(r),"value":json.loads(r["value"])} for r in history_rows[:100]],
                "next_before":history_rows[99]["id"] if len(history_rows)>100 else None}


def retag(store,rubric,item_refs):
    with store.connect(write=True) as db:
        marks=",".join("?" for _ in item_refs)
        retired=db.execute(f"""UPDATE item_tags SET active=0 WHERE rubric=? AND origin='agent' AND active=1
                              AND ref IN ({marks})""",(rubric,*item_refs)).rowcount
    return {"status":"ok","retired":retired}
