"""Import selected MediaCrawler JSON outputs. No login, browser session or network is used."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import re
from urllib.parse import urlsplit

from .models import Batch

# Candidate field mappings, with support scoped to the supplied export version.
PROFILES = {
    "xhs": ("note_id", ("desc",), ("time",), "www.xiaohongshu.com", "/explore/"),
    "dy": ("aweme_id", ("desc",), ("create_time",), "www.douyin.com", "/video/"),
    "bili": ("video_id", ("desc", "description"), ("create_time", "pubdate"), "www.bilibili.com", "/video/"),
    "zhihu": ("content_id", ("content_text", "desc"), ("created_time",), "www.zhihu.com", None),
    "ks": ("video_id", ("desc",), ("create_time",), "www.kuaishou.com", "/short-video/"),
    "wb": ("note_id", ("content",), ("create_time","create_date_time"), "m.weibo.cn", "/detail/"),
    "tieba": ("note_id", ("desc",), ("publish_time",), "tieba.baidu.com", "/p/"),
}
METRICS = ("liked_count","collected_count","comment_count","share_count","like_count",
           "voteup_count","video_play_count","video_comment","video_like","video_share","view_count",
           "disliked_count","video_favorite_count","video_share_count","video_coin_count","video_danmaku",
           "viewd_count","comments_count","shared_count","total_replay_num")
FIELDS=("type","content_type","question_id","tags","tag_list","duration","aweme_type","video_type",
        "tieba_name","tieba_link","total_replay_page")


def count(value):
    match=re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([万亿千kKwWmM]?)",str(value).strip().replace(",",""))
    if not match:
        return None
    digits,unit=match.groups()
    magnitude={"":1,"万":10000,"亿":100000000,"千":1000,"k":1000,"w":10000,"m":1000000}
    return int(Decimal(digits)*magnitude[unit.casefold()])


def measured(value):
    return {"reported":value,"count":count(value),"approximate":bool(re.search(r"[万亿千kKmMwW]",str(value)))}


def assets_list(value):
    if isinstance(value,str):
        return [v.strip() for v in value.split(",") if v.strip()]
    if isinstance(value,list):
        return value
    if value is None:
        return []
    raise ValueError("expected media references as list or comma-separated string")


def first(obj, *keys):
    return next((obj[k] for k in keys if obj.get(k) is not None and obj.get(k)!=""),None)


def as_time(value):
    if value in (None, "", 0, "0"):
        return None
    if str(value).isdigit():
        ts=int(value)
        if ts>100000000000:
            ts/=1000
        try:
            return datetime.fromtimestamp(ts,tz=timezone.utc).isoformat()
        except (OverflowError,OSError,ValueError) as exc:
            raise ValueError("invalid exported timestamp") from exc
    try:
        dt=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone(timedelta(hours=8)))).isoformat()
    except ValueError:
        return None


def link(value):
    if not isinstance(value,str):
        return None
    parsed=urlsplit(value)
    return value if parsed.scheme in ("http","https") and parsed.hostname and parsed.username is None else None


def evidence(ident,text,**extra):
    return {"id":str(ident),"text":str(text),"origin":"source",**extra}


def import_export(platform,contents,comments=None):
    if not isinstance(contents,list) or (comments is not None and not isinstance(comments,list)):
        raise ValueError("MediaCrawler exports must be JSON arrays")
    if any(not isinstance(row,dict) for row in contents) or any(not isinstance(row,dict) for row in comments or []):
        raise ValueError("each exported record must be an object")
    id_field,bodies,times,host,prefix=PROFILES[platform]
    replies=defaultdict(list)
    for c in comments or []:
        post=first(c,id_field,"post_id","bvid")
        if platform=="zhihu" and post is not None:
            post=first(c,"content_type"),str(post)
        elif post is not None:
            post=str(post)
        if post is None:
            raise ValueError("comment has no recognized post ID")
        replies[post].append(c)

    items=[]
    provenance={}
    for obj in contents:
        ident=first(obj,*((id_field,"bvid") if platform=="bili" else (id_field,)))
        if ident is None:
            raise ValueError(f"missing {id_field}; export version may not be compatible")
        ident=str(ident)
        if platform=="bili":
            # Prefer BV in URL when available; accept legacy video_id values as av IDs.
            public=first(obj,"bvid") or (ident if not ident.isdigit() else "av"+ident)
        else:
            public=ident
        url=next((u for k in ("note_url","aweme_url","video_url","content_url","url")
                  if (u:=link(obj.get(k))) and urlsplit(u).hostname in
                  (host,host.removeprefix("www."), *({"wb":["www.weibo.cn"],"zhihu":["zhuanlan.zhihu.com"]}.get(platform,[]))) and (prefix is None or urlsplit(u).path.startswith(prefix))),None)
        if not url and prefix and re.fullmatch(r"[A-Za-z0-9_-]+",public):
            url="https://"+host+prefix+public
        if not url:
            raise ValueError("missing recognized canonical post URL")
        title=first(obj,"title","desc") or ""
        body=str(first(obj,*bodies) or "")
        assets=[]
        media_fields = {
            "xhs": (("image","image_list"),("video","video_url")),
            "dy": (("image","note_download_url"),("video","video_download_url"),("audio","music_download_url")),
            "bili": (), "ks": (("video","video_play_url"),), "wb": (), "tieba": (), "zhihu": (),
        }[platform]
        media_fields=(*media_fields,("cover","cover_url"),("cover","video_cover_url"))
        seen_assets=set()
        for kind,key in media_fields:
            for index,value in enumerate(assets_list(obj.get(key)),1):
                url_value=link(value if isinstance(value,str) else value.get("url") if isinstance(value,dict) else None)
                if (kind,_strip_query(url_value)) in seen_assets and url_value:
                    continue
                seen_assets.add((kind,_strip_query(url_value)))
                assets.append(evidence(f"{key}-{index}",f"{kind} {index}",
                    **({"image_number":index} if kind=="image" else {}),
                    value={"kind":kind,"reference":_strip_query(url_value),"read":False,"source_field":key}))
        playback = obj.get("media_watch_playback") if platform == "dy" else None
        if playback in ("direct", "mse_blob", "prohibited"):
            for asset in assets:
                if asset["value"]["kind"] == "video":
                    asset["value"]["playback"] = playback
                elif playback == "prohibited" and asset["value"]["kind"] == "audio":
                    asset["value"]["playback"] = playback
            if not any(asset["value"]["kind"] == "video" for asset in assets):
                assets.append(evidence("video-playback", "video playback", value={"kind":"video","playback":playback}))
        sections={}
        coverage={}
        if any(key in obj for key in bodies):
            sections["body"]=[evidence(f"body-{i//4000}",body[i:i+4000]) for i in range(0,len(body),4000)]
            coverage["body"]={"state":"sampled","reason":"text fields available in export"}
        desc=obj.get("desc")
        if platform=="zhihu" and isinstance(desc,str) and desc and desc!=body:
            sections["body"].extend(evidence(f"description-{i//4000}",desc[i:i+4000],field_name="desc")
                                    for i in range(0,len(desc),4000))
        if assets or any(key in obj for _,key in media_fields):
            sections["attachments"]=assets
            coverage["attachments"]={"state":"sampled","reason":"references in export; files not fetched"}
        metrics=[evidence(key,str(obj[key]),field_name=key,value=measured(obj[key])) for key in METRICS if obj.get(key) is not None]
        if metrics:
            sections["metrics"]=metrics
            coverage["metrics"]={"state":"sampled","reason":"exported platform fields and raw units"}
        fields=[evidence(key,str(obj[key]),field_name=key,value=obj[key])
                for key in FIELDS if obj.get(key) is not None]
        if fields:
            sections["platform_fields"]=fields
            coverage["platform_fields"]={"state":"sampled","reason":"recognized fields in export"}
        if comments is not None:
            cs={}
            keys=([(first(obj,"content_type"),ident),(None,ident)] if platform=="zhihu"
                  else [ident,*([str(obj["bvid"])] if platform=="bili" and obj.get("bvid") and str(obj["bvid"])!=ident else [])])
            for c in (row for key in keys for row in replies.pop(key,[])):
                cid=first(c,"comment_id","id")
                text=c.get("content",c.get("text"))
                pictures=assets_list(c.get("pictures"))
                if cid is None or (text is None and not pictures):
                    raise ValueError("unrecognized comment fields")
                parent=first(c,"parent_comment_id","parent_id")
                author_hash=first(c,"creator_hash")
                post_hash=first(obj,"creator_hash")
                extra={key:measured(c[key]) for key in (
                    "like_count","comment_like_count","sub_comment_count","dislike_count") if c.get(key) is not None}
                if pictures:
                    extra["attachments"]=[{"kind":"image","image_number":n,"reference":_strip_query(link(pic))}
                                          for n,pic in enumerate(pictures,1)]
                cs[str(cid)]=evidence(cid,text or "",parent_id=str(parent) if str(parent) not in ("0","None","") else None,
                                      author=first(c,"nickname","user_nickname"),
                                      author_id=hashlib.sha256((platform+":"+str(author_hash)).encode()).hexdigest()[:32] if author_hash else None,
                                      is_creator=(author_hash==post_hash) if author_hash and post_hash else None,
                                      published_at=as_time(first(c,"publish_time","create_time","time")),
                                      value=extra or None)
            sections["comments"]=list(cs.values())
            reported=first(obj,"comment_count","video_comment","comments_count","total_replay_num")
            coverage["comments"]={"state":"sampled","platform_reported_count":count(reported),
                                  "reason":"comment export; completeness and sort order not known"}
        author=first(obj,"creator_hash","user_id","author_id","mid")
        # Scope raw IDs to their source and don't expose them directly.
        author_id=hashlib.sha256((platform+":"+str(author)).encode()).hexdigest()[:32] if author is not None else None
        native_id=f"{first(obj,'content_type') or 'unknown'}:{ident}" if platform=="zhihu" else ident
        data={"id":native_id,"title":str(title)[:1000],"url":_strip_query(url),
              "author_name":first(obj,"nickname","user_nickname","author"),
              "published_at":as_time(first(obj,*times)),"edited_at":as_time(first(obj,"updated_time","last_update_time")),
              "sections":sections,"coverage":coverage}
        keyword=obj.get("source_keyword")
        if isinstance(keyword,str) and keyword.strip() and len(keyword)<=1200 and not any(ord(c)<32 for c in keyword):
            provenance[native_id]=[keyword.strip()]
        duration=obj.get("duration")
        if platform=="bili" and isinstance(duration,str) and re.fullmatch(r"(?:\d{1,3}:)?\d{1,3}:[0-5]\d",duration):
            data["duration_s"]=sum(int(part)*60**i for i,part in enumerate(reversed(duration.split(":"))))
        if author_id is not None:
            data["author_id"]=author_id
        items.append(data)
    if replies:
        raise ValueError("comments reference posts not found in this export")
    return Batch.model_validate({"source":"mediacrawler-"+platform,"items":items,"query_provenance":provenance})


def _strip_query(url):
    if not url:
        return None
    return urlsplit(url)._replace(query="",fragment="").geturl()
