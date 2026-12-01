"""Public Reddit Atom feed demo; a community feed is not Reddit site search."""
import re
import socket
import urllib.error
from urllib.parse import urlsplit

from .feeds import https_get, parse_feed
from .models import Batch

COMMUNITY=re.compile(r'[A-Za-z0-9][A-Za-z0-9_]{1,20}\Z')

def community_name(value):
    value=value.strip().lower().removeprefix('r/')
    if not COMMUNITY.fullmatch(value):
        raise ValueError('use a Reddit community name, such as r/Python')
    return value


def batch_for(community, raw, *, demo=False):
    if not COMMUNITY.fullmatch(community):
        raise ValueError('invalid Reddit community')
    source=('reddit-demo-' if demo else 'reddit-')+community.lower()
    batch=parse_feed(source,raw)
    items=[]
    for item in batch.items:
        url=urlsplit(item.url)
        parts=url.path.strip('/').split('/')
        if (url.scheme!='https' or url.hostname not in ('www.reddit.com','reddit.com','old.reddit.com')
                or len(parts)<4 or parts[0].lower()!='r' or parts[1].lower()!=community.lower()
                or parts[2]!='comments' or not re.fullmatch(r'[a-z0-9]+',parts[3])):
            continue
        item.id=parts[3]
        item.url=f'https://www.reddit.com/r/{community.lower()}/comments/{item.id}/'
        if item.author_id==source:
            item.author_id=None
            item.author_name=item.author_name or None
            item.model_fields_set.discard('author_id')
        if 'body' in item.coverage:
            item.coverage['body'].reason=('offline fixture; no live Reddit fetch' if demo else
                'public community Atom entry; thread and comments not fetched')
        items.append(item)
    if batch.items and not items:
        raise ValueError('feed did not include posts from the configured community')
    return Batch(source=source,items=list({i.id:i for i in items}.values()))


def fetch(store, community):
    if not COMMUNITY.fullmatch(community):
        return {'status':'unsupported','reason':'invalid_community'}
    source='reddit-'+community.lower()
    try:
        batch=batch_for(community,https_get(f'https://www.reddit.com/r/{community}/new/.rss'))
        return {**store.ingest(batch,candidate_limit=20),'posts_observed':len(batch.items),
                'scope':'public_community_feed_window'}
    except urllib.error.HTTPError as exc:
        if exc.code==429:
            h=exc.headers.get('Retry-After','')
            from email.utils import parsedate_to_datetime
            from time import time
            from math import ceil
            try:
                delay=int(h) if h.isdigit() and len(h)<=12 else ceil(parsedate_to_datetime(h).timestamp()-time())
            except (ValueError,TypeError,OverflowError):
                delay=0
            return {'status':'rate_limited','reason':'reddit_http_429','http_status':429,'retry_after_seconds':max(900,delay)}
        if exc.code in (401,403):
            store.failed(source,'reddit_access_denied')
            return {'status':'paused','reason':'reddit_access_denied','http_status':exc.code}
        reason='reddit_http_error'
        store.failed(source,reason)
        return {'status':'failed','reason':reason,'http_status':exc.code}
    except urllib.error.URLError as exc:
        reason='reddit_dns_unavailable' if isinstance(exc.reason,socket.gaierror) else 'reddit_connection_unavailable'
    except (OSError,ValueError,TypeError,SyntaxError):
        reason='reddit_feed_unavailable'
    store.failed(source,reason)
    return {'status':'failed','reason':reason}
