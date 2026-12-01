"""Public web observations and one official, operator-selected release feed."""
import hashlib
import ipaddress
import json
import re
import time
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from pydantic import Field, model_validator

from .feeds import NoRedirect, MAX_INPUT
from .models import Batch, Record
from . import platform_compat as locks

REPO_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}$"
ORIGIN = Literal["ego", "browser-use", "web-reader", "operator", "changedetection"]
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}")


def public_url(raw):
    u = urlsplit(raw)
    if (u.scheme != "https" or not u.hostname or u.username is not None or u.port is not None
            or any(c.isspace() or ord(c) < 32 or c == "\\" for c in raw)):
        raise ValueError("supply an HTTPS public reference")
    host = u.hostname.encode("idna").decode("ascii").rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("use a public site name")
    if not DOMAIN.fullmatch(host) or set(host.split(".")) & {"gov","gouv","gob","mil"} or host.endswith(".local"):
        raise ValueError("unsupported site scope")
    params = ""
    if host == "mp.weixin.qq.com" and u.path == "/s":
        public_ids = {k:v for k,v in parse_qsl(u.query,max_num_fields=50)
                      if k in {"__biz","mid","idx","sn"} and re.fullmatch(r"[A-Za-z0-9_=+-]{1,180}",v)}
        if not {"__biz","mid","idx"} <= public_ids.keys():
            raise ValueError("use a stable public article link")
        # sn is only used as a locator by some links; do not vary identity with it.
        params = urlencode(sorted((k,v) for k,v in public_ids.items() if k!="sn"))
    return urlunsplit(("https",host,u.path or "/",params,""))


class Observation(Record):
    url: str = Field(min_length=9,max_length=2048)
    title: str = Field(max_length=1000)
    excerpt: str = Field(min_length=1,max_length=16000)
    published_at: str | None = Field(None,max_length=80)
    author_name: str | None = Field(None,max_length=200)
    kind: Literal["article","product","update","listing","discussion","document","other"] = "other"
    page: int | None = Field(None,ge=1,le=10000)

    @model_validator(mode="after")
    def has_material(self):
        if not self.excerpt.strip() or (self.page and self.kind!="document"):
            raise ValueError("supply observed text and use page numbers only for documents")
        return self


class Capture(Record):
    origin: ORIGIN
    observations: list[Observation] = Field(min_length=1,max_length=10)
    query: str | None = Field(None,min_length=1,max_length=300)


def import_observations(store, observations, origin, query=None):
    items={}
    for obs in observations:
        url=public_url(obs.url)
        ident=hashlib.sha256((url+(f"#page={obs.page}" if obs.page else "")).encode()).hexdigest()
        if ident in items:
            raise ValueError("duplicate citation")
        captured={"method":origin,"kind":obs.kind,"host":urlsplit(url).hostname}
        if obs.page:
            captured["page"]=obs.page
            url+=f"#page={obs.page}"
        items[ident]={"id":ident,"url":url,"title":obs.title.strip(),"published_at":obs.published_at,
                      "author_name":obs.author_name,"sections":{
                          "body":[{"id":"observed-text","origin":"source","text":obs.excerpt.strip(),"url":url}],
                          "platform_fields":[{"id":"capture","origin":"source","text":"externally supplied excerpt",
                                              "field_name":"web_capture","value":captured}]},
                      "coverage":{"body":{"state":"sampled","reason":"caller-supplied excerpt, not independently fetched"},
                                  "platform_fields":{"state":"sampled","reason":"caller-supplied capture metadata"}}}
    batch=Batch.model_validate({"source":"open-web","items":list(items.values()),
                               "query_provenance":{ident:[query] for ident in items} if query else {}})
    result=store.ingest(batch,candidate_limit=len(items),source_kind="web_reference")
    return {**result,"scope":"imported_web_excerpts","live_fetch_performed":False}


def github_releases(source, repo):
    if not re.fullmatch(REPO_PATTERN,repo) or repo.rsplit("/",1)[1] in {".",".."}:
        raise ValueError("invalid repository owner/name")
    req=Request(f"https://api.github.com/repos/{repo}/releases?per_page=10",
                headers={"Accept":"application/vnd.github+json","User-Agent":"media-watch (public release reader)"})
    with build_opener(NoRedirect()).open(req,timeout=12) as response:
        payload=response.read(MAX_INPUT+1)
    if len(payload)>MAX_INPUT:
        raise ValueError("release list too large")
    rows=json.loads(payload)
    if not isinstance(rows,list):
        raise ValueError("expected a release list")
    items=[]
    for row in rows[:10]:
        if not isinstance(row,dict) or row.get("draft"):
            continue
        ident,raw=row.get("id"),row.get("html_url")
        if type(ident) is not int or ident<1 or not isinstance(raw,str):
            raise ValueError("invalid release identity")
        url=public_url(raw)
        if not url.lower().startswith(f"https://github.com/{repo.lower()}/releases/tag/"):
            raise ValueError("release does not match the configured repository")
        body=(row.get("body") or "")[:32000]
        author=(row.get("author") or {}).get("login")
        items.append({"id":f"{repo.lower()}:{ident}","title":(row.get("name") or row.get("tag_name") or "")[:1000],
                      "url":url,"author_id":author,"published_at":row.get("published_at"),
                      "sections":{"body":[{"id":"release-notes","origin":"source","text":body}] if body else [],
                                  "platform_fields":[{"id":"release-type","origin":"source","text":"prerelease" if row.get("prerelease") else "release",
                                                      "field_name":"release_type"}]},
                      "coverage":{"body":{"state":"sampled" if body else "unknown","reason":"release API notes only; assets not read"},
                                  "platform_fields":{"state":"sampled","reason":"one page of up to ten repository releases"}}})
    return Batch.model_validate({"source":source,"items":items})


def poll_github(store, source, repo, interval_seconds=3600):
    # One request lane for all configured repositories in this database.
    with store.path.with_suffix(store.path.suffix+".github.lock").open("a+") as lease:
        try:
            locks.flock(lease,locks.LOCK_EX|locks.LOCK_NB)
        except BlockingIOError:
            return {"status":"busy","source":source,"reason":"github_lane_in_use"}
        with store.connect() as db:
            paused=db.execute("SELECT value FROM meta WHERE key='github_releases_paused'").fetchone()
        if paused:
            return {"status":"paused","source":source,"reason":paused[0],
                    "next_action":"review_github_access_then_run_media_watch_resume_github_releases"}
        current=time.time()
        key="github_release_last:"+repo.lower()
        with store.connect(write=True) as db:
            last=db.execute("SELECT value FROM meta WHERE key=?",(key,)).fetchone()
            due=float(last[0])+max(interval_seconds,3600) if last else 0
            if due>current:
                return {"status":"cooldown","source":source,"reason":"github_release_poll_interval",
                        "retry_after_seconds":max(1,int(due-current)),
                        "next_action":"wait_for_next_scheduled_poll"}
            db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",(key,str(current)))
        try:
            return {**store.ingest(github_releases(source,repo),source_kind="release_feed"),"scope":"ten_public_repository_releases"}
        except HTTPError as exc:
            code=exc.code
            if code in {401,403,429}:
                reason=f"github_http_{code}"
                with store.connect(write=True) as db:
                    db.execute("INSERT OR REPLACE INTO meta VALUES ('github_releases_paused',?)",(reason,))
                store.failed(source,reason)
                return {"status":"paused","source":source,"reason":reason,
                        "next_action":"review_github_access_then_run_media_watch_resume_github_releases"}
            reason=f"github_http_{code}"
        except (OSError,ValueError,TypeError,AttributeError):
            reason="github_release_feed_unavailable"
        store.failed(source,reason)
        return {"status":"failed","source":source,"reason":reason,
                "next_action":"check_public_repository_and_provider_status"}


def resume_github(store):
    with store.path.with_suffix(store.path.suffix+".github.lock").open("a+") as lease:
        try:
            locks.flock(lease,locks.LOCK_EX|locks.LOCK_NB)
        except BlockingIOError:
            return {"status":"busy","reason":"github_lane_in_use"}
        with store.connect(write=True) as db:
            db.execute("DELETE FROM meta WHERE key='github_releases_paused'")
    return {"status":"ok","scope":"github_release_poll"}
