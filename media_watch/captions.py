"""Import UTF-8 SRT or WebVTT sidecar text from a local, authorized file."""
from hashlib import sha256
from html import unescape
import re

from .models import Item

STAMP = r"(?:[0-9]{2,4}:)?[0-9]{2}:[0-9]{2}[.,][0-9]{3}"
TIMING = re.compile(rf"^({STAMP})\s+-->\s+({STAMP})(?:\s.*)?$")
EXTERNAL = re.compile(r"external:[0-9a-f]{16}\Z")


def timestamp(value):
    parts=value.replace(",",".").split(":")
    seconds,ms=parts[-1].split(".")
    minute=int(parts[-2])
    hour=int(parts[-3]) if len(parts)==3 else 0
    if int(seconds)>=60 or (len(parts)==3 and minute>=60):
        raise ValueError("invalid caption timestamp")
    return ((hour*60+minute)*60+int(seconds))*1000+int(ms)


def parse_captions(raw, asset_id, origin, offset_ms=0):
    text=raw.decode("utf-8-sig").replace("\r\n","\n").strip()
    if text.startswith("WEBVTT"):
        _,_,text=text.partition("\n\n")
    sections=[]
    ranges=[]
    for block in re.split(r"\n[ \t]*\n",text):
        if not block.strip() or re.match(r"^(NOTE(?:\s|$)|STYLE\s|REGION\s)",block):
            continue
        lines=block.splitlines()
        at=0 if "-->" in lines[0] else 1
        if len(lines)<=at or not (match:=TIMING.fullmatch(lines[at].strip())):
            raise ValueError("invalid SRT/WebVTT cue")
        start,end=map(timestamp,match.groups())
        if start>=end:
            raise ValueError("caption end must follow start")
        msg=unescape(re.sub(r"<[^>]*>","","\n".join(lines[at+1:]).strip()))
        if msg:
            sections.append({"id":f"{asset_id}:{origin}:{offset_ms}:{len(sections)+1}","asset_id":asset_id,
                             "start_ms":start+offset_ms,"end_ms":end+offset_ms,"origin":origin,"text":msg})
            ranges.append((start+offset_ms,end+offset_ms))
    if not sections:
        raise ValueError("no readable caption cues")
    merged=[]
    for start,end in sorted(ranges):
        if merged and start<=merged[-1][1]:
            merged[-1][1]=max(end,merged[-1][1])
        else:
            merged.append([start,end])
    return sections,merged


def item_with_captions(item,raw,asset_id,origin,offset_ms=0,extra=None,*,parsed=None,reject_derived=False):
    if origin not in ("caption","asr","translation") or not 0<=offset_ms<=43200000:
        raise ValueError("invalid transcript origin or offset")
    from .models import Evidence
    meta=dict(extra or {})
    assets=item.sections.get("attachments", [])
    found=next((e for e in assets if e.id==asset_id),None)
    if found is None:
        if not EXTERNAL.fullmatch(asset_id) or not meta.get("source_url"):
            raise ValueError("use an existing audio/video reference or an external ID with a media source URL")
        if any(isinstance(e.value,dict) and e.value.get("kind") in ("audio","video") for e in assets):
            raise ValueError("use the existing audio/video asset ID")
        Evidence.valid_url(meta["source_url"])
    elif isinstance(found.value,dict) and found.value.get("kind") in ("image","cover","document"):
        raise ValueError("transcripts require audio or video evidence")
    meta.setdefault("transcription_source",{
        "asr":"external_asr","caption":"imported_caption","translation":"translation"}[origin])
    if reject_derived and found and isinstance(found.value,dict) and found.value.get("derived_from_asset_id"):
        raise ValueError("attach to the source asset and pass the window offset on the original timeline")
    segments,ranges=parsed if parsed is not None else parse_captions(raw,asset_id,origin,offset_ms)
    prefix=f"{asset_id}:{origin}:{offset_ms}:"
    data=item.model_dump(mode="json")
    rest=[row for row in data["sections"].get("transcript",[])
          if not row["id"].startswith(prefix) and
          not (row.get("asset_id")==asset_id and row["origin"]==origin and offset_ms==0 and
               row["id"].startswith(asset_id+":cue:"))]
    for row in segments:
        row["value"]=meta
        if meta.get("source_url"):
            row["url"]=meta["source_url"]
    data["sections"]["transcript"]=sorted(rest+segments,key=lambda row:(row.get("asset_id") or "",row.get("start_ms") or 0,row["id"]))
    all_cues=data["sections"]["transcript"]
    one_timeline=all(row.get("asset_id")==asset_id for row in all_cues)
    if one_timeline:
        ranges=[]
        for start,end in sorted((row["start_ms"],row["end_ms"]) for row in all_cues
                                if row.get("start_ms") is not None and row.get("end_ms") is not None):
            if ranges and start<=ranges[-1][1]:
                ranges[-1][1]=max(end,ranges[-1][1])
            else:
                ranges.append([start,end])
    report_ranges=one_timeline and len(ranges)<=100
    data["coverage"]["transcript"]={
        "state":"sampled","reason":"imported timed cues; full media coverage not asserted"
              + ("; ranges omitted (more than 100 or multiple assets)" if not report_ranges else ""),
        "ranges_ms":ranges if report_ranges else [],
    }
    return Item.model_validate(data)


def write_captions(store,source,native_id,raw,asset_id,origin,offset_ms=0,*,source_url=None,platform_caption=False):
    if platform_caption and (origin!="caption" or not source_url):
        raise ValueError("platform captions require caption origin and a source URL")
    extra={}
    if source_url:
        from .models import Evidence
        if not source_url.strip():
            raise ValueError("provide a source URL")
        extra["source_url"]=Evidence.valid_url(source_url)
    if platform_caption:
        extra["transcription_source"]="platform_caption"
    segments,ranges=parse_captions(raw,asset_id,origin,offset_ms)
    result=store.enrich(source,native_id,lambda item:item_with_captions(
        item,raw,asset_id,origin,offset_ms,extra,parsed=(segments,ranges),reject_derived=True))
    from .store import dump
    ref=sha256(dump([source,native_id]).encode()).hexdigest()
    return {**result,"item_ref":ref,"snapshot_ref":store.item(ref,None).get("snapshot_ref"),
            "segments":len(segments),"ranges":len(ranges),
            "transcript_start_ms":ranges[0][0],"transcript_end_ms":ranges[-1][1]}
