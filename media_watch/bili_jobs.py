"""Durable, bounded evidence collection from indexed Bilibili candidates."""
from . import platform_compat as fcntl
import hashlib
import json
import sqlite3
import secrets
import time

from .collect import fetch_detail, live_search
from .store import dump, now

MAX_ACTIVE=10
MAX_ATTEMPTS=3
PAUSE_CHECK_SECONDS=60


def enqueue(store, cfg, refs, comments, replies, media):
    if "bili" not in cfg.detail_platforms:
        return {"status":"platform_not_enabled"}
    if not 1<=len(refs)<=20 or not 0<=comments<=10 or (replies and not comments):
        return {"status":"invalid_options"}
    refs=list(dict.fromkeys(refs))
    for ref in refs:
        item=store.item(ref,None)
        if item["status"]!="ok" or item["source"]!="mediacrawler-bili":
            return {"status":"invalid_bilibili_item","item_ref":ref}
    options={"comments":comments,"replies":replies,"media":media}
    items=[{"item_ref":ref,"status":"pending","attempts":0,"last_run":None,
            "media_ready":False,"comments_ready":False,"snapshot_ref":None,"root_comments_seen":0,
            "replies_seen":0,"video_asset_ids":[],"audio_asset_ids":[],"reason":None} for ref in refs]
    return _enqueue(store,["evidence",sorted(refs),options],"evidence",options,items)


def enqueue_search(store, cfg, searches):
    if "bili" not in cfg.live_search_platforms:
        return {"status":"platform_not_enabled"}
    if not 1<=len(searches)<=6:
        return {"status":"invalid_options"}
    plans={}
    for plan in searches:
        query=plan["query"].strip()
        page=plan["page"]
        if not 1<=len(query)<=160 or query.startswith("-") or "," in query or any(ord(c)<32 for c in query):
            return {"status":"invalid_query"}
        if type(page) is not int or not 1<=page<=5:
            return {"status":"invalid_page"}
        normalized={"query":query,"page":page,"latest":plan["latest"]}
        plans.setdefault(dump(normalized),normalized)
    items=[{**plan,"status":"pending","attempts":0,"reason":None,"leads":[]}
           for plan in plans.values()]
    return _enqueue(store,["search",sorted(plans)],"search",{},items)


def _enqueue(store, identity, kind, options, items):
    job_key=hashlib.sha256(dump(identity).encode()).hexdigest()
    timestamp=now()
    with store.connect(write=True) as db:
        existing=db.execute("""SELECT id FROM bili_evidence_jobs WHERE next_at IS NOT NULL
                               AND json_extract(work,'$.job_key')=? LIMIT 1""",(job_key,)).fetchone()
        if existing:
            job_id=existing["id"]
        else:
            if db.execute("SELECT count(*) FROM bili_evidence_jobs WHERE next_at IS NOT NULL").fetchone()[0]>=MAX_ACTIVE:
                return {"status":"queue_full","active_job_limit":MAX_ACTIVE}
            job_id=secrets.token_hex(16)
            work={"kind":kind,"requested":options,"block":None,"items":items,"job_key":job_key}
            db.execute("INSERT INTO bili_evidence_jobs VALUES (?,?,?,?,?)",
                       (job_id,timestamp,timestamp,time.time(),dump(work)))
    return status(store,job_id)


def status(store, job_id):
    with store.connect() as db:
        row=db.execute("SELECT * FROM bili_evidence_jobs WHERE id=?",(job_id,)).fetchone()
    if not row:
        return {"status":"not_found","job_id":job_id}
    work=json.loads(row["work"])
    work.pop("job_key",None)
    counts={k:sum(x.get("status")==k for x in work.get("items",[]) if isinstance(x,dict)) for k in ("pending","ok","partial")}
    if work.get("worker_failure"):
        state="failed"
    elif work.get("cancelled"):
        state="cancelled"
    elif not counts["pending"]:
        state="partial" if counts["partial"] else "ok"
    else:
        state=work["block"]["status"] if work["block"] else "queued"
    return {"status":state,"job_id":job_id,"created_at":row["created_at"],"updated_at":row["updated_at"],
            "next_check_at_epoch":row["next_at"],"counts":counts,**work,
            "scope":("selected_search_pages_only" if work.get("kind")=="search" else
                     "selected_items_and_sampled_comments; media requires local analysis")}


def cancel(store, job_id):
    # A request already in flight may finish and save evidence; cancellation
    # prevents future work and never deletes data.
    with store.connect(write=True) as db:
        row=db.execute("SELECT next_at,work FROM bili_evidence_jobs WHERE id=?",(job_id,)).fetchone()
        if row and row["next_at"] is not None:
            work=json.loads(row["work"])
            work.update(cancelled=True,block=None)
            db.execute("UPDATE bili_evidence_jobs SET next_at=NULL,updated_at=?,work=? WHERE id=?",
                       (now(),dump(work),job_id))
    return status(store,job_id)


def _save(store, job_id, work, next_at):
    with store.connect(write=True) as db:
        db.execute("UPDATE bili_evidence_jobs SET next_at=?,updated_at=?,work=? WHERE id=? AND next_at IS NOT NULL",
                   (next_at,now(),dump(work),job_id))


def _defer(store, job_id, work, result):
    state=result["status"]
    if state not in {"busy","rate_limited","cooldown","paused","login_required"}:
        return False
    work["block"]={k:result[k] for k in ("status","reason","retry_after_seconds","manual_resume_required",
                                        "manual_login_required","failure_kind","next_action")
                   if k in result}
    delay=result.get("retry_after_seconds",PAUSE_CHECK_SECONDS if state in {"paused","login_required"} else 10)
    _save(store,job_id,work,time.time()+max(1,delay))
    return True


def _finish(store, job_id, work):
    _save(store,job_id,work,time.time() if any(x["status"]=="pending" for x in work["items"]) else None)


def _search_step(store, cfg, job_id, work, item):
    if "bili" not in cfg.live_search_platforms:
        return _defer(store,job_id,work,{"status":"paused","reason":"platform_not_enabled"})
    if not _save_before_run(store,job_id,work,cfg.limits.min_platform_interval_seconds):
        return
    result=live_search(store,cfg,"bili",item["query"],20,item["latest"],None,page=item["page"],background=True)
    if result.get("posts_observed") is not None:
        leads={c["item_ref"]:c for c in item["leads"]}
        for src in result.get("items",[]):
            if not isinstance(src,dict) or not src.get("item_ref"):
                item["invalid_leads"]=item.get("invalid_leads",0)+1
                continue
            leads[src["item_ref"]]={k:src.get(k) for k in
                                   ("item_ref","url","published_at","author_id","snapshot_ref")}
            title=src.get("title")
            leads[src["item_ref"]]["title"]=title[:180] if isinstance(title,str) else ""
        item["leads"]=list(leads.values())
        item["has_more"]=result.get("has_more")
    if _defer(store,job_id,work,result):
        return
    item["attempts"]+=1
    item["reason"]=result.get("reason")
    if result["status"]=="ok":
        item.update(status="ok")
    elif (item["attempts"]>=MAX_ATTEMPTS or result.get("failure_kind")=="local_setup" or result["status"] in
          {"invalid_query","unsupported_filter","not_configured","guard_unavailable"}):
        item.update(status="partial",reason=item["reason"] or result["status"])
    if item["status"]=="pending" and result.get("retry_after_seconds"):
        _defer(store,job_id,work,{**result,"status":"cooldown"})
        return
    return _finish(store,job_id,work)


def _coverage(store, work_item, wanted):
    ref=work_item["item_ref"]
    with store.connect() as db:
        row,status_code=store.revision(db,ref,None)
        if status_code!="ok":
            return status_code
        evidence=store.evidence_map(db,row["seq"])
        doc=json.loads(row["data"])
    comments=evidence.get("comments",[])
    work_item["snapshot_ref"]=row["seq"]
    work_item["root_comments_seen"]=sum(not c.get("parent_id") for c in comments)
    work_item["replies_seen"]=len(comments)-work_item["root_comments_seen"]
    comment_count=doc["coverage"].get("comments",{}).get("platform_reported_count")
    comments_ready=(wanted["comments"]==0 or
                    (comment_count==0 and not comments) or
                    (work_item["root_comments_seen"]>=wanted["comments"] and
                     (not wanted["replies"] or work_item["replies_seen"]>0)))
    vault=store.path.parent/"media-watch-assets"
    from .media import retained_path
    media_ids={"video":[],"audio":[]}
    for entry in evidence.get("attachments",[]):
        v=entry.get("value")
        if (isinstance(v,dict) and v.get("kind") in media_ids and not v.get("derived_from_asset_id")
                and retained_path(vault,entry)):
            media_ids[v["kind"]].append(entry["id"])
    work_item.update(video_asset_ids=media_ids["video"],audio_asset_ids=media_ids["audio"],
                     media_ready=not wanted["media"] or any(media_ids.values()),
                     comments_ready=comments_ready)
    # A discovery record remains a lead until one detail snapshot has been observed.
    body=doc["coverage"].get("body",{})
    has_detail=bool(work_item.get("detail_observed") or
                    (body.get("reason")=="text fields available in export" and doc.get("id")))
    return "ready" if has_detail and comments_ready and work_item["media_ready"] else "pending"


def step(store, cfg):
    """Process at most one candidate, with the same persistent account guard."""
    lock_path=store.path.with_suffix(store.path.suffix+".bili-evidence.lock")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with store.connect() as db:
            row=db.execute("""SELECT * FROM bili_evidence_jobs WHERE next_at<=?
                              ORDER BY next_at,created_at LIMIT 1""",(time.time(),)).fetchone()
        if not row:
            return
        work={}
        try:
            work=json.loads(row["work"])
            return _advance(store,cfg,row["id"],work)
        except sqlite3.Error:
            raise
        except Exception as exc:
            if not isinstance(work,dict):
                work={}
            _save(store,row["id"],{**work,"worker_failure":{
                "reason":"worker_error","failure_kind":type(exc).__name__}},None)


def _advance(store,cfg,job_id,work):
    wanted=work["requested"]
    item=next((x for x in work["items"] if x["status"]=="pending"),None)
    if item is None:
        raise ValueError("job has no pending items")
    work["block"]=None
    if work.get("kind")=="search":
        return _search_step(store,cfg,job_id,work,item)
    coverage=_coverage(store,item,wanted)

    if coverage in {"not_found","withdrawn","snapshot_unavailable"}:
        item.update(status="partial",reason=coverage)
        return _finish(store,job_id,work)
    if coverage=="ready":
        item.update(status="ok",reason=None)
        return _finish(store,job_id,work)
    if "bili" not in cfg.detail_platforms:
        work["block"]={"status":"paused","reason":"platform_not_enabled"}
        return _save(store,job_id,work,time.time()+PAUSE_CHECK_SECONDS)
    # Persist a recovery time before calling MC. A restarted process does not
    # immediately resend after a crash; verified existing evidence is reused.
    if not _save_before_run(store,job_id,work,cfg.limits.min_platform_interval_seconds):
        return
    comments=0 if item["comments_ready"] else wanted["comments"]
    media=not item["media_ready"]
    result=fetch_detail(store,cfg,item["item_ref"],comments,bool(comments and wanted["replies"]),media,background=True)
    state=result["status"]
    if result.get("posts_observed"):
        item["detail_observed"]=True
        coverage=_coverage(store,item,wanted)
    if _defer(store,job_id,work,result):
        return

    item["attempts"]+=1
    item["last_run"]={k:result[k] for k in ("status","reason","observed_platform_httpx_sends",
                       "posts_observed","root_comments_observed","comments_observed") if k in result}
    if coverage=="ready":
        item.update(status="ok",reason=None)
    elif result.get("failure_kind")=="local_setup" or state in {
                   "not_found","withdrawn","invalid_options","not_configured","unsupported_item_selector",
                   "platform_not_enabled","guard_unavailable"}:
        item.update(status="partial",reason=result.get("reason") or state)
    elif (item["attempts"]>=MAX_ATTEMPTS or
          (not result.get("reason") and item.get("detail_observed") and
           (not media or item["media_ready"]) and comments)):
        # Repeating a successfully returned short first comment page does
        # not add coverage. Expose the achieved count instead of retrying it.
        if not item["media_ready"]:
            reason="video_not_retained"
        elif item["root_comments_seen"]<wanted["comments"]:
            reason="comment_sample_below_requested"
        else:
            reason="reply_sample_unavailable"
        item.update(status="partial",reason=result.get("reason") or reason)
    if item["status"]=="pending" and result.get("retry_after_seconds"):
        _defer(store,job_id,work,{**result,"status":"cooldown"})
        return
    return _finish(store,job_id,work)


def _save_before_run(store, job_id, work, seconds):
    with store.connect(write=True) as db:
        return db.execute("""UPDATE bili_evidence_jobs SET next_at=?,updated_at=?,work=?
                             WHERE id=? AND next_at IS NOT NULL""",
                          (time.time()+seconds,now(),dump(work),job_id)).rowcount==1
