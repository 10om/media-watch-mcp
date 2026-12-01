"""YouTube public metadata search with a persisted local daily search budget."""
from datetime import datetime, time, timedelta
from . import platform_compat as fcntl
from zoneinfo import ZoneInfo
import json
import os
import re
import urllib.error
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .feeds import NoRedirect
from .models import Batch, Coverage, Evidence

URL='https://www.googleapis.com/youtube/v3/search'
MAX_BYTES=2*1024*1024


def status(store):
    if not os.environ.get('MEDIA_WATCH_YOUTUBE_API_KEY','').strip():
        return {'status':'not_configured','reason':'youtube_api_key_missing'}
    today=datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat()
    with store.connect() as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('youtube_control','youtube_quota','youtube_comment_quota')")}
        paused=db.execute('SELECT paused FROM youtube_control WHERE id=1').fetchone() if 'youtube_control' in tables else None
        search_quota=db.execute('SELECT searches,paused FROM youtube_quota WHERE day=?',(today,)).fetchone() if 'youtube_quota' in tables else None
        comment_quota=db.execute('SELECT requests FROM youtube_comment_quota WHERE day=?',(today,)).fetchone() if 'youtube_comment_quota' in tables else None
    stopped=bool((paused and paused[0]) or (search_quota and search_quota['paused']))
    searches=search_quota['searches'] if search_quota else 0
    comment_requests=comment_quota['requests'] if comment_quota else 0
    return {'status':'paused' if stopped else 'ready',
            'quota_day_pacific':today,'local_searches_used':search_quota['searches'] if search_quota else 0,
            'local_comment_requests_used':comment_requests,
            'local_daily_search_cap':100,'local_daily_comment_cap':100,
            'search_available':not stopped and searches<100,'comments_available':not stopped and comment_requests<100,
            'note':'local counts do not include other users of the Google project'}


def _locked(store,action):
    with store.path.with_suffix(store.path.suffix+'.youtube.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status':'busy','reason':'youtube_in_progress','retry_after_seconds':10}
        return action()


def search(store,query,limit=20,order='relevance',page_token=None):
    return _locked(store,lambda: _search(store,query,limit,order,page_token))


def _search(store,query,limit=20,order='relevance',page_token=None):
    key=os.environ.get('MEDIA_WATCH_YOUTUBE_API_KEY','').strip()
    if not key:
        return {'status':'not_configured','reason':'youtube_api_key_missing','items':[]}
    if not query.strip():
        return {'status':'invalid_query','items':[]}
    if page_token is not None and (not isinstance(page_token,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,512}',page_token)):
        return {'status':'invalid_request','reason':'invalid_page_token','items':[]}
    pacific=ZoneInfo('America/Los_Angeles')
    current=datetime.now(pacific)
    today=current.date().isoformat()
    with store.connect(write=True) as db:
        db.execute('CREATE TABLE IF NOT EXISTS youtube_quota(day TEXT PRIMARY KEY, searches INTEGER NOT NULL, paused INTEGER NOT NULL DEFAULT 0)')
        db.execute('CREATE TABLE IF NOT EXISTS youtube_control(id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL DEFAULT 0)')
        db.execute('INSERT OR IGNORE INTO youtube_control VALUES (1,0)')
        db.execute('INSERT OR IGNORE INTO youtube_quota VALUES (?,0,0)',(today,))
        quota=db.execute('SELECT searches,paused FROM youtube_quota WHERE day=?',(today,)).fetchone()
        if db.execute('SELECT paused FROM youtube_control WHERE id=1').fetchone()[0] or quota['paused']:
            return {'status':'paused','reason':'youtube_api_refused_manual_resume_required','items':[]}
        if quota['searches']>=100:
            reset=datetime.combine(current.date()+timedelta(days=1),time.min,pacific)
            return {'status':'rate_limited','reason':'local_daily_search_limit',
                    'retry_after_seconds':max(1,int(reset.timestamp()-current.timestamp()+0.999)),'items':[]}
        db.execute('UPDATE youtube_quota SET searches=searches+1 WHERE day=?',(today,))
    params={'part':'snippet','type':'video','q':query.strip(),'maxResults':limit,'order':order,'key':key}
    if page_token:
        params['pageToken']=page_token
    request=Request(URL+'?'+urlencode(params),headers={'Accept':'application/json','User-Agent':'media-watch-youtube/1.0'})
    try:
        with build_opener(NoRedirect()).open(request,timeout=15) as response:
            raw=response.read(MAX_BYTES+1)
        if len(raw)>MAX_BYTES:
            return {'status':'failed','reason':'response_too_large','items':[]}
        doc=json.loads(raw)
        if not isinstance(doc,dict) or not isinstance(doc.get('items'),list):
            raise ValueError('invalid response')
        items=[]
        for row in doc['items']:
            if not isinstance(row,dict) or not isinstance(row.get('id'),dict) or not isinstance(row.get('snippet'),dict):
                continue
            ident=row['id'].get('videoId')
            snippet=row['snippet']
            if not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z0-9_-]{11}',ident):
                continue
            description=snippet.get('description') or ''
            if not isinstance(description,str):
                continue
            items.append({'id':ident,'url':'https://www.youtube.com/watch?v='+ident,
                'title':str(snippet.get('title') or '')[:1000],
                'author_id':snippet.get('channelId') or None,'author_name':str(snippet.get('channelTitle') or '')[:200] or None,
                'published_at':snippet.get('publishedAt') or None,
                'sections':{'body':[{'id':'search-description','text':description[:32000],'origin':'source'}]},
                'coverage':{'body':{'state':'sampled','reason':'search description only; not video speech'},
                            'transcript':{'state':'unknown','reason':'video audio and captions not fetched'},
                            'comments':{'state':'unknown','reason':'comments not fetched'}}})
        batch=Batch.model_validate({'source':'youtube-search','items':list({item['id']:item for item in items}.values())})
        result=store.ingest(batch,candidate_limit=limit,metadata_only=True,query=query)
        next_token=doc.get('nextPageToken')
        if not isinstance(next_token,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,512}',next_token):
            next_token=None
        return {**result,'scope':'youtube_search_one_page','posts_observed':len(batch.items),
                'sorted_by':order,'has_more':bool(next_token),'next_page_token':next_token,
                'quota_day_pacific':today,'local_searches_used':quota['searches']+1,
                'not_covered':['comments','video_speech','media_files','complete_search_results']}
    except urllib.error.HTTPError as error:
        if error.code in (401,403,429):
            with store.connect(write=True) as db:
                db.execute('UPDATE youtube_control SET paused=1 WHERE id=1')
            return {'status':'paused','reason':'youtube_api_refused_or_quota','http_status':error.code,'items':[]}
        return {'status':'failed','reason':'youtube_http_error','http_status':error.code,'items':[]}
    except (OSError,ValueError,TypeError,KeyError):
        return {'status':'failed','reason':'youtube_search_unavailable','items':[]}


def comments(store,ref,limit=20):
    return _locked(store,lambda: _comments(store,ref,limit))


def _comments(store,ref,limit):
    key=os.environ.get('MEDIA_WATCH_YOUTUBE_API_KEY','').strip()
    if not key:
        return {'status':'not_configured','reason':'youtube_api_key_missing'}
    item=store.item(ref,None)
    if item['status']!='ok':
        return item
    if item['source']!='youtube-search' or not re.fullmatch(r'[A-Za-z0-9_-]{11}',item['native_id']):
        return {'status':'unsupported','reason':'indexed_youtube_search_video_required'}
    current=datetime.now(ZoneInfo('America/Los_Angeles'))
    today=current.date().isoformat()
    with store.connect(write=True) as db:
        db.execute('CREATE TABLE IF NOT EXISTS youtube_control(id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL DEFAULT 0)')
        db.execute('CREATE TABLE IF NOT EXISTS youtube_comment_quota(day TEXT PRIMARY KEY, requests INTEGER NOT NULL)')
        db.execute('INSERT OR IGNORE INTO youtube_control VALUES(1,0)')
        db.execute('INSERT OR IGNORE INTO youtube_comment_quota VALUES(?,0)',(today,))
        if db.execute('SELECT paused FROM youtube_control WHERE id=1').fetchone()[0]:
            return {'status':'paused','reason':'youtube_api_refused_manual_resume_required'}
        count=db.execute('SELECT requests FROM youtube_comment_quota WHERE day=?',(today,)).fetchone()[0]
        if count>=100:
            reset=datetime.combine(current.date()+timedelta(days=1),time.min,current.tzinfo)
            return {'status':'rate_limited','reason':'local_daily_comment_limit',
                    'retry_after_seconds':max(1,int(reset.timestamp()-current.timestamp()+0.999))}
        db.execute('UPDATE youtube_comment_quota SET requests=requests+1 WHERE day=?',(today,))
    params={'part':'snippet,replies','videoId':item['native_id'],'maxResults':limit,'order':'time','textFormat':'plainText','key':key}
    request=Request('https://www.googleapis.com/youtube/v3/commentThreads?'+urlencode(params),headers={'Accept':'application/json','User-Agent':'media-watch-youtube/1.0'})
    try:
        with build_opener(NoRedirect()).open(request,timeout=15) as response:
            raw=response.read(MAX_BYTES+1)
        if len(raw)>MAX_BYTES:
            return {'status':'failed','reason':'response_too_large'}
        doc=json.loads(raw)
        if not isinstance(doc,dict) or not isinstance(doc.get('items'),list):
            raise ValueError('invalid response')
        rows={}
        def add(entry,parent=None):
            if not isinstance(entry,dict) or not isinstance(entry.get('snippet'),dict):
                return
            ident=entry.get('id')
            snippet=entry['snippet']
            text=snippet.get('textDisplay')
            if not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,200}',ident) or not isinstance(text,str):
                return
            author=snippet.get('authorChannelId')
            author=author.get('value') if isinstance(author,dict) else None
            if not isinstance(author,str) or not 0<len(author)<=200:
                author=None
            name=snippet.get('authorDisplayName')
            date=snippet.get('publishedAt')
            rows[ident]=Evidence(id=ident,text=text[:32000],origin='source',parent_id=parent,
                author_id=author,author=name[:200] if isinstance(name,str) else None,
                is_creator=(author==item['author_id']) if author and item.get('author_id') else None,
                published_at=date[:80] if isinstance(date,str) else None,
                url='https://www.youtube.com/watch?v='+item['native_id']+'&lc='+ident)
        for thread in doc['items'][:limit]:
            if not isinstance(thread,dict) or not isinstance(thread.get('snippet'),dict):
                continue
            top=thread['snippet'].get('topLevelComment')
            add(top)
            top_id=top.get('id') if isinstance(top,dict) else None
            replies=thread.get('replies')
            if top_id in rows and isinstance(replies,dict) and isinstance(replies.get('comments'),list):
                for reply in replies['comments'][:5]:
                    add(reply,top_id)
        def update(record):
            record.sections['comments']=list(rows.values())
            record.coverage['comments']=Coverage(state='sampled',selection='latest top-level threads and inline replies',
                reason='one page; replies may be truncated and omitted comments are not evidence of deletion')
            return record
        store.enrich(item['source'],item['native_id'],update)
        return {'status':'ok','item_ref':ref,'snapshot_ref':store.item(ref,None)['snapshot_ref'],
                'posts_observed':1,'comments_observed':len(rows),'comment_sample_exported':True,
                'comment_sample_ids':list(rows),'scope':'one_page_latest_threads_inline_replies',
                'has_more':bool(doc.get('nextPageToken')),'not_covered':['all_comments','all_replies','video_speech']}
    except urllib.error.HTTPError as error:
        if error.code in (401,403,429):
            with store.connect(write=True) as db:
                db.execute('UPDATE youtube_control SET paused=1 WHERE id=1')
            return {'status':'paused','reason':'youtube_api_refused_or_quota','http_status':error.code}
        return {'status':'failed','reason':'youtube_comments_http_error','http_status':error.code}
    except (OSError,ValueError,TypeError,KeyError):
        return {'status':'failed','reason':'youtube_comments_unavailable'}
