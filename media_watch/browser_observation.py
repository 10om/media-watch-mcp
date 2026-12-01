"""Import bounded, already-observed browser evidence. Does not control a browser."""
import hashlib
import re
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from pydantic import Field, model_validator

from .models import Batch, Record

Platform = Literal["xhs","bili","dy","ks","wb","tieba","zhihu","reddit","youtube","x"]
Browser = Literal["ego","browser-use","playwright"]
HOSTS = {
    "xhs":("xiaohongshu.com",), "bili":("bilibili.com",), "dy":("douyin.com",),
    "ks":("kuaishou.com",), "wb":("weibo.com","weibo.cn"), "tieba":("tieba.baidu.com",),
    "zhihu":("zhihu.com",), "reddit":("reddit.com",), "youtube":("youtube.com",),
    "x":("x.com","twitter.com"),
}


class Comment(Record):
    text: str = Field(min_length=1,max_length=4000)
    url: str | None = Field(None,max_length=2048)


class Observation(Record):
    url: str = Field(max_length=2048)
    title: str = Field(default="",max_length=1000)
    body: str | None = Field(None,max_length=16000)
    published_at: str | None = Field(None,max_length=80)
    comments: list[Comment] = Field(default_factory=list,max_length=20)

    @model_validator(mode="after")
    def has_evidence(self):
        if not any(v and v.strip() for v in (self.title,self.body)) and not self.comments:
            raise ValueError("provide visible post evidence")
        return self


def _location(platform,raw,*,comment=False):
    p=urlsplit(raw)
    host=p.hostname or ""
    if (p.scheme!="https" or p.username is not None or p.port is not None or
            not any(host==name or host.endswith("."+name) for name in HOSTS[platform]) or
            not p.path or p.path=="/"):
        raise ValueError("use a direct HTTPS page URL on the selected platform")
    query=""
    if platform=="youtube" and p.path=="/watch":
        video=parse_qs(p.query).get("v",[])
        if len(video)!=1 or len(video[0])!=11 or not all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in video[0]):
            raise ValueError("use a direct YouTube video link")
        query=urlencode({"v":video[0]})
    return urlunsplit(("https",host,p.path.rstrip("/"),query,p.fragment if comment and re.fullmatch(r"[A-Za-z0-9_-]{1,120}",p.fragment) else ""))


def import_observations(store, browser, platform, observations, query=None):
    items={}
    for obs in observations:
        url=_location(platform,obs.url)
        identifier=hashlib.sha256(url.encode()).hexdigest()
        if identifier in items:
            raise ValueError("duplicate page observation")
        reason="selected visible page excerpts; not complete platform content"
        sections={}
        if obs.body:
            sections["body"]=[{"id":"visible-text","origin":"source","text":obs.body}]
        if obs.comments:
            rows={}
            for comment in obs.comments:
                target=_location(platform,comment.url,comment=True) if comment.url else None
                key=hashlib.sha256((target or comment.text).encode()).hexdigest()
                rows[key]={"id":key,"origin":"source","text":comment.text,"url":target,
                           "value":{"identity":"browser_observation_not_platform_comment_id"}}
            sections["comments"]=list(rows.values())
        sections["platform_fields"]=[{"id":"capture_mode","field_name":"capture_mode","origin":"source",
                                      "text":"visible browser evidence","value":browser}]
        items[identifier]={"id":identifier,"url":url,"title":obs.title,"published_at":obs.published_at,
                           "sections":sections,"coverage":{k:{"state":"sampled","reason":reason} for k in sections}}
    batch=Batch.model_validate({"source":f"{browser}-{platform}","items":list(items.values()),
                                "query_provenance":{ref:[query] for ref in items} if query else {}})
    result=store.ingest(batch,candidate_limit=20)
    return {**result,"scope":"imported_browser_observations","live_fetch_performed":False,
            "not_covered":["full_platform","full_history","media_files","stable_comment_ids"]}
