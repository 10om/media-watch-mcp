"""Optional approved Reddit OAuth site search, with bounded, durable pacing."""
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import time
import urllib.error
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener

from .feeds import NoRedirect
from .models import Batch
from . import reddit_guard

URL='https://oauth.reddit.com/search'
MAX_BYTES=2*1024*1024


def search(store,query,limit=20,sort='relevance',timeframe='all',page_token=None):
    token=os.environ.get('MEDIA_WATCH_REDDIT_ACCESS_TOKEN','').strip()
    agent=os.environ.get('MEDIA_WATCH_REDDIT_USER_AGENT','').strip()
    if not token or not agent:
        return {'status':'not_configured','reason':'reddit_oauth_token_and_user_agent_required','items':[]}
    if '\n' in token or '\r' in token or '\n' in agent or '\r' in agent or not query.strip():
        return {'status':'invalid_request','items':[]}
    if page_token is not None and (not isinstance(page_token,str) or not re.fullmatch(r't3_[a-z0-9]{1,32}',page_token)):
        return {'status':'invalid_request','reason':'invalid_page_token','items':[]}
    return reddit_guard.run(store,lambda: _search(store,query,limit,sort,timeframe,token,agent,page_token))


def _search(store,query,limit,sort,timeframe,token,agent,page_token):
    params={'q':query.strip(),'limit':limit,'sort':sort,'t':timeframe,'type':'link','raw_json':1}
    if page_token:
        params['after']=page_token
    url=URL+'?'+urlencode(params)
    request=Request(url,headers={'Authorization':'Bearer '+token,'User-Agent':agent,'Accept':'application/json'})
    try:
        with build_opener(NoRedirect()).open(request,timeout=15) as response:
            raw=response.read(MAX_BYTES+1)
        if len(raw)>MAX_BYTES:
            return {'status':'failed','reason':'response_too_large','items':[]}
        data=json.loads(raw)['data']
        rows=data['children']
        if not isinstance(rows,list):
            raise ValueError('invalid listing')
        items=[]
        for child in rows[:limit]:
            row=child.get('data',{}) if isinstance(child,dict) else {}
            ident=row.get('id')
            path=row.get('permalink')
            if not isinstance(ident,str) or not re.fullmatch(r'[a-z0-9]+',ident) or not isinstance(path,str):
                continue
            parsed=urlsplit('https://www.reddit.com'+path)
            if parsed.hostname!='www.reddit.com' or not re.fullmatch(r'/r/[A-Za-z0-9_]+/comments/[a-z0-9]+/[^?#]*',parsed.path):
                continue
            text=row.get('selftext') if isinstance(row.get('selftext'),str) else ''
            author=row.get('author')
            author_id=hashlib.sha256(('reddit:'+author).encode()).hexdigest()[:32] if isinstance(author,str) and author not in ('[deleted]','') else None
            try:
                published=datetime.fromtimestamp(float(row['created_utc']),timezone.utc).isoformat()
            except (KeyError,TypeError,ValueError,OverflowError,OSError):
                published=None
            items.append({'id':ident,'url':'https://www.reddit.com'+parsed.path,
                'title':str(row.get('title') or '')[:1000], 'author_id':author_id,'published_at':published,
                'sections':{'body':[{'id':'post-body','text':text[:32000],'origin':'source'}]},
                'coverage':{'body':{'state':'sampled','reason':'search listing selftext; linked media and external pages not read'},
                            'comments':{'state':'unknown','reason':'comments not fetched'}}})
        batch=Batch.model_validate({'source':'reddit-search','items':list({i['id']:i for i in items}.values())})
        result=store.ingest(batch,candidate_limit=limit,metadata_only=True,query=query)
        next_token=data.get('after')
        if not isinstance(next_token,str) or not re.fullmatch(r't3_[a-z0-9]{1,32}',next_token):
            next_token=None
        return {**result,'scope':'reddit_oauth_search_one_page','posts_observed':len(batch.items),
                'has_more':bool(next_token),'next_page_token':next_token,'sorted_by':sort,'timeframe':timeframe,
                'not_covered':['comments','media','complete_search_results']}
    except urllib.error.HTTPError as error:
        if error.code in (401,403,429):
            return {'status':'paused','reason':'reddit_api_refusal_manual_review','http_status':error.code,'items':[]}
        return {'status':'failed','reason':'reddit_api_http_error','http_status':error.code,'items':[]}
    except (OSError,ValueError,TypeError,KeyError):
        return {'status':'failed','reason':'reddit_api_unavailable','items':[]}
