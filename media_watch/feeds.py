"""Read admin-configured HTTPS RSS/Atom sources without executing page content."""
import hashlib
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET

from .models import Batch

MAX_INPUT = 4 * 1024 * 1024


class Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script","style"):
            self.hidden += 1
        if tag in ("p","div","br","li") and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script","style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(text):
    p = Text()
    p.feed(text)
    p.close()
    return "\n".join(line.strip() for line in "".join(p.parts).splitlines() if line.strip())


def media_references(entry, base, html):
    """Keep visible feed media references only; never fetch them here."""
    found = []
    def add(raw, kind, field):
        if not raw or len(found) >= 100:
            return
        try:
            parts = urlsplit(urljoin(base, raw))
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
                return
            # Feed URLs can contain bearer tokens or expiring signatures.
            url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
            if len(url) > 2048 or (kind, url) in {(k, u) for k, u, _ in found}:
                return
            found.append((kind, url, field))
        except ValueError:
            return

    class MediaHTML(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag in ("img", "video", "audio"):
                add(attrs.get("src"), {"img":"image", "video":"video", "audio":"audio"}[tag], "html")
                if tag == "video":
                    add(attrs.get("poster"), "image", "html_poster")
    parser = MediaHTML()
    parser.feed(html or "")
    parser.close()
    for child in entry.iter():
        tag = child.tag.split("}")[-1]
        mime = (child.get("type") or "").lower()
        if tag == "enclosure" or (tag == "link" and child.get("rel") == "enclosure") or (tag in ("content", "thumbnail") and child.get("url")):
            kind = "image" if mime.startswith("image/") or tag == "thumbnail" else "video" if mime.startswith("video/") else "audio" if mime.startswith("audio/") else "reference"
            add(child.get("url") or child.get("href"), kind, tag)
    return [{"id":"feed-media-" + hashlib.sha256((kind+"\0"+url).encode()).hexdigest(),
             "text":kind, "origin":"source", "value":{"kind":kind,"reference":url,"read":False,"source_field":field}}
            for kind, url, field in found]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def https_get(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise ValueError("feed requires a directly reachable HTTPS URL")
    request = Request(url, headers={"User-Agent":"media-watch/0.1 (RSS reader)",
                                   "Accept":"application/atom+xml, application/rss+xml, application/xml, text/xml"})
    with build_opener(NoRedirect()).open(request, timeout=12) as response:
        data = response.read(MAX_INPUT+1)
    if len(data)>MAX_INPUT:
        raise ValueError("feed exceeds limit")
    return data


def parse_feed(source, data):
    # Parse as UTF-8 to reject DTD before giving XML to ElementTree.
    text=data.decode("utf-8-sig")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper() or "\x00" in text:
        raise ValueError("unsupported XML")
    root=ET.fromstring(text)

    def name(element):
        return element.tag.split("}")[-1]

    def children(element, tag):
        return [c for c in element if name(c)==tag]

    def scalar(element,*tags):
        for tag in tags:
            for c in children(element,tag):
                val="".join(c.itertext()).strip()
                if val:
                    return val
        return None

    if name(root)=="rss":
        channels=children(root,"channel")
        if len(channels)!=1:
            raise ValueError("invalid RSS channel")
        entries=children(channels[0],"item")
    elif name(root)=="feed":
        entries=children(root,"entry")
    else:
        raise ValueError("unsupported feed format")

    items=[]
    for entry in entries:
        url=next((c.get("href") or c.text for c in children(entry,"link")
                  if c.get("rel","alternate")=="alternate"), None)
        if not url or urlsplit(url).scheme not in ("http","https"):
            raise ValueError("entry lacks an absolute source link")
        raw_id=scalar(entry,"videoId","id","guid") or url
        ident=raw_id if len(raw_id)<=200 else hashlib.sha256(raw_id.encode()).hexdigest()
        author=next(iter(children(entry,"author")),None)
        author_name=(scalar(author,"name") if author is not None else None) or scalar(entry,"creator")
        author_id=scalar(entry,"channelId")
        if not author_id and author is not None:
            author_id=scalar(author,"uri")
        if not author_id:
            author_id=source  # stable channel identity scoped to this feed, not a verified person
        full=scalar(entry,"encoded","content")
        snippet=scalar(entry,"description","summary")
        body=plain(full or snippet or "")
        segments=[{"id":f"body-{i//4000}","text":body[i:i+4000],"origin":"source"}
                  for i in range(0,len(body),4000)]
        assets=media_references(entry,url,full or snippet or "")
        sections={"body":segments}
        coverage={"body":{"state":"sampled" if body else "unknown",
                          "reason":"feed text only; publisher article not fetched"}}
        if assets:
            sections["attachments"]=assets
            coverage["attachments"]={"state":"sampled","reason":"feed media references only; files not fetched; URL query removed"}
        items.append({
            "id":ident,"title":scalar(entry,"title") or "","url":url,
            "author_id":author_id,"author_name":author_name,
            "published_at":scalar(entry,"published","pubDate"),
            "edited_at":scalar(entry,"updated"),
            "sections":sections,"coverage":coverage})
    return Batch.model_validate({"source":source,"items":items})
