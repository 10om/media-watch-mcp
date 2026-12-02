"""Bounded trend hints from current, explicitly tagged evidence; no live requests."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import urlsplit, urlunsplit

from . import tags

MAX_REVISIONS=1200

ROUTES = {
    "search":{"tools":["search","get_capabilities","list_collectors","start_research","queue_collect","queue_item_evidence","get_research",
                       "search_youtube","search_reddit_site","search_amap_places",
                       "import_browser_observations","import_web_observations","get_evidence"],
              "scope":"Search index and configured sources; use a client web tool for new external links."},
    "track":{"tools":["list_sources","create_topic_monitor","create_creator_monitor",
                      "create_thread_monitor","create_reddit_monitor","put_watch","get_updates","get_monitor_events"],
             "scope":"Native monitoring on supported sources; poll configured feeds and releases separately."},
    "discover":{"tools":["list_sources","discover_activity","list_untagged","put_tags",
                         "search_trade_signals","get_evidence"],
                "scope":"Growth hints from indexed samples and your selected versioned topic labels."},
}


def route(name, read_only, available):
    keys=[name] if name else list(ROUTES)
    return {"status":"ok","mode":"read_only" if read_only else "local_writable",
            "routes":{k:{"scope":ROUTES[k]["scope"],
                         **({"tools":[t for t in ROUTES[k]["tools"] if not read_only or t in available]}
                            if name else {})} for k in keys}}


def sample(store,rubric,window_hours,limit,sources):
    now=datetime.now(timezone.utc)
    cutoff=(now-timedelta(hours=window_hours)).isoformat(timespec="seconds")
    start=(now-timedelta(hours=2*window_hours)).isoformat(timespec="seconds")
    marks=",".join("?" for _ in sources)
    source_filter=(f" AND i.source IN ({marks})" if sources else
                   " AND i.source IN (SELECT source FROM sources WHERE source_kind='social_ugc')")
    clusters=defaultdict(lambda:{"recent":[],"prior":[]})
    recent=[]
    seen_urls,seen_hashes=set(),set()
    excluding=defaultdict(int)
    with store.connect() as db:
        # The most recent revision per item plus a distinct first observation. Changes
        # to old items don't become new posts. Bound inspection even for large indexes.
        rows=db.execute(f"""SELECT i.source,i.ref,r.seq,r.data,r.content_hash,
                       (SELECT first.observed_at FROM revisions first WHERE first.ref=i.ref
                        ORDER BY first.seq LIMIT 1) AS first_seen
             FROM (SELECT seq,ref,observed_at,data,content_hash FROM revisions
                   WHERE observed_at>=? ORDER BY observed_at DESC,seq DESC LIMIT ?) r
             JOIN items i ON i.ref=r.ref
             WHERE i.withdrawn=0 AND r.seq=(SELECT max(seq) FROM revisions WHERE ref=i.ref)
             {source_filter} ORDER BY first_seen,r.seq""",(start,MAX_REVISIONS,*sources)).fetchall()
        # Detect clipping independently of withdrawals, repeated revisions or source filters.
        truncated=db.execute("""SELECT 1 FROM revisions WHERE observed_at>=?
                                ORDER BY observed_at DESC,seq DESC LIMIT 1 OFFSET ?""",(start,MAX_REVISIONS)).fetchone() is not None
        for row in rows:
            if row["first_seen"]<start:
                excluding["observed_before_windows"]+=1
                continue
            doc=json.loads(row["data"])
            tag=tags.effective(db,row["ref"],rubric,row["content_hash"])
            value=lambda key:tag.get(key,{}).get("value")
            if value("is_ad") or value("novelty")=="duplicate" or value("authority")=="repost":
                excluding["tagged_promotion_or_repost"]+=1
                continue
            parsed=urlsplit(doc["url"])
            # URLs are already stored as references; ignore fragment and tracking
            # parameters, preserving content selectors when URLs use them.
            key=urlunsplit((parsed.scheme,parsed.netloc.lower(),parsed.path.rstrip("/"),parsed.query,""))
            fingerprint=row["content_hash"]
            if key in seen_urls or (fingerprint and fingerprint in seen_hashes):
                excluding["matching_url_or_content"]+=1
                continue
            seen_urls.add(key)
            if fingerprint:
                seen_hashes.add(fingerprint)
            entry={"item_ref":row["ref"],"snapshot_ref":row["seq"],"source":row["source"],
                   "url":doc["url"],"title":doc["title"],"host":parsed.hostname,
                   "first_observed_at":row["first_seen"],"published_at":doc.get("published_at")}
            is_recent=row["first_seen"]>=cutoff
            if cid:=value("story_cluster"):
                clusters[cid]["recent" if is_recent else "prior"].append(entry)
            elif is_recent:
                recent.append(entry)
    growing=[]
    for cid,windows in clusters.items():
        a,b=windows["recent"],windows["prior"]
        if len(a)>=2 and len(a)>len(b):
            growing.append({"story_cluster":cid,"recent_count":len(a),"prior_count":len(b),
                            "distinct_hosts":len({r["host"] for r in a}),
                            "distinct_sources":len({r["source"] for r in a}),"examples":a[-5:]})
    growing.sort(key=lambda r:(r["distinct_hosts"],r["recent_count"]-r["prior_count"],r["recent_count"],r["story_cluster"]),reverse=True)
    return {"status":"ok","scope":"indexed_first_observations_not_platform_trends",
            "rubric":rubric,"older_window_starts":start,"recent_window_starts":cutoff,
            "window_hours":window_hours,"samples_considered":min(len(rows),MAX_REVISIONS),
            "scan_truncated":truncated,"excluded":dict(excluding),"candidates":growing[:limit],
            "unclustered_recent":list(reversed(recent[-limit:])),
            "note":"Current tags determine cluster membership. Sources and hosts are not proof of independent authors."}
