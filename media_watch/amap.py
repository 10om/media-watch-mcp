"""Bounded read-only AMap POI lookup. API keys never enter responses or logs."""
from datetime import datetime
from zoneinfo import ZoneInfo
import json
import os
import urllib.error
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .feeds import NoRedirect

URL='https://restapi.amap.com/v5/place/text'
MAX_BYTES=2*1024*1024


def status(store):
    """Read local quota and pause state without creating tables or sending requests."""
    if not os.environ.get('AMAP_MAPS_API_KEY','').strip():
        return {'status':'not_configured','reason':'amap_web_service_key_missing'}
    today=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    with store.connect() as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('amap_quota','amap_control')")}
        paused=db.execute('SELECT paused FROM amap_control WHERE id=1').fetchone() if 'amap_control' in tables else None
        quota=db.execute('SELECT requests FROM amap_quota WHERE day=?',(today,)).fetchone() if 'amap_quota' in tables else None
    count=quota[0] if quota else 0
    return {'status':'paused' if paused and paused[0] else 'rate_limited' if count>=100 else 'ready',
            'local_requests_used':count,'local_daily_request_cap':100,'quota_day_china':today}


def search(store,keywords,region=None,city_limit=False,page=1,limit=20):
    key=os.environ.get('AMAP_MAPS_API_KEY','').strip()
    if not key:
        return {'status':'not_configured','reason':'amap_web_service_key_missing','items':[]}
    if not keywords.strip() or len(keywords.strip())>80 or (city_limit and not region):
        return {'status':'invalid_request','reason':'keywords and, for city_limit, region are required','items':[]}
    today=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    with store.connect(write=True) as db:
        db.execute('CREATE TABLE IF NOT EXISTS amap_quota(day TEXT PRIMARY KEY, requests INTEGER NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS amap_control(id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL)')
        db.execute('INSERT OR IGNORE INTO amap_control VALUES (1,0)')
        db.execute('INSERT OR IGNORE INTO amap_quota VALUES (?,0)',(today,))
        if db.execute('SELECT paused FROM amap_control WHERE id=1').fetchone()[0]:
            return {'status':'paused','reason':'amap_refusal_manual_resume_required','items':[]}
        count=db.execute('SELECT requests FROM amap_quota WHERE day=?',(today,)).fetchone()[0]
        if count>=100:
            return {'status':'rate_limited','reason':'local_daily_limit','items':[]}
        db.execute('UPDATE amap_quota SET requests=requests+1 WHERE day=?',(today,))
    params={'key':key,'keywords':keywords.strip(),'page_num':page,'page_size':limit,'show_fields':'business'}
    if region:
        params.update(region=region,city_limit='true' if city_limit else 'false')
    request=Request(URL+'?'+urlencode(params),headers={'Accept':'application/json','User-Agent':'media-watch/1.0'})
    def pause():
        with store.connect(write=True) as db:
            db.execute('UPDATE amap_control SET paused=1 WHERE id=1')
    try:
        with build_opener(NoRedirect()).open(request,timeout=15) as response:
            raw=response.read(MAX_BYTES+1)
        if len(raw)>MAX_BYTES:
            return {'status':'failed','reason':'response_too_large','items':[]}
        doc=json.loads(raw)
        if not isinstance(doc,dict):
            raise ValueError('invalid response')
        if doc.get('status')!='1':
            pause()
            code=str(doc.get('infocode',''))
            return {'status':'paused','reason':'amap_api_error_manual_review','error_code':code if code.isdigit() and len(code)<=10 else None,'items':[]}
        if not isinstance(doc.get('pois'),list):
            raise ValueError('missing pois')
        items=[]
        for poi in doc['pois'][:limit]:
            if not isinstance(poi,dict):
                continue
            business=poi.get('business') if isinstance(poi.get('business'),dict) else {}
            def field(value):
                return value[:1000] if isinstance(value,str) and value else None
            items.append({k:field(poi.get(k)) for k in ('id','name','location','address','type','typecode','pname','cityname','adname','adcode')})
            items[-1]['business']={k:field(business.get(k)) for k in ('business_area','opentime_today','opentime_week','rating','cost','tag')}
        return {'status':'ok','source':'amap_web_service','scope':'one_poi_search_page',
                'observed_at':datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds'),
                'query':keywords.strip(),'region':region,'city_limit':city_limit,'page':page,
                'items':items,'local_requests_used':count+1,'local_day':today,
                'limitations':['POI search is not complete; same query returns at most 200 results',
                               'ratings and costs are provider fields, not reviewed evidence',
                               'reviews and real transaction prices are not returned',
                               'local request count excludes other applications using the key']}
    except urllib.error.HTTPError as error:
        if error.code in (401,403,429):
            pause()
            return {'status':'paused','reason':'amap_http_refusal_manual_review','http_status':error.code,'items':[]}
        return {'status':'failed','reason':'amap_http_error','http_status':error.code,'items':[]}
    except (OSError,ValueError,TypeError):
        return {'status':'failed','reason':'amap_request_unavailable','items':[]}
