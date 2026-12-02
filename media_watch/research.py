"""Persisted cross-source research and monitor cycles. Network work runs outside DB transactions."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from . import platform_compat as fcntl
import hashlib
import logging
import json
import re
import secrets
import sqlite3
import time
from typing import Literal, Optional
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from . import collect, reddit, relevance, trade
from .models import Record
from .capabilities import API_SEARCH, configured
from .store import Store, dump, fold

MAX_ACTIVE=16
MAX_ROWS=600
MAX_FAILURES=3
LEASE_SECONDS=600
CREATOR_SCOPES={'bili':'latest_uploads','tieba':'profile_post_sample','wb':'original_and_forwarded_posts',
                'zhihu':'answers_only','dy':'profile_work_sample','xhs':'profile_note_sample','ks':'profile_work_sample'}
WAITABLE={'busy','cooldown','rate_limited'}
STOPPED={'paused','login_required','platform_not_enabled','not_configured','guard_unavailable','unsupported'}


class Angle(Record):
    name: str=Field(min_length=1,max_length=70)
    queries: list[str]=Field(min_length=1,max_length=4)
    evidence_terms: list[str]=Field(default_factory=list,max_length=6,
        description="Optional literal alternatives expected in a quotable passage for this angle.")
    trade_signal: Optional[Literal['offer','asking_quote','claimed_transaction','platform_rule']]=Field(
        default=None,description="When requested, the matched sentence must also contain this rule-based transaction signal.")
    evidence_sections: list[Literal['body','comments','transcript','image_text','visual']]=Field(
        default_factory=lambda:['body','comments','transcript','image_text','visual'],min_length=1,max_length=5)
    kind: Literal['experience','records','risks','discussion']='discussion'

    @model_validator(mode='after')
    def validate_queries(self):
        self.name=' '.join(self.name.split())
        self.queries=list(dict.fromkeys(query.strip() for query in self.queries))
        self.evidence_terms=list(dict.fromkeys(fold(term.strip()) for term in self.evidence_terms))
        if any(not term or len(term)>60 or ',' in term or any(ord(c)<32 for c in term) for term in self.evidence_terms):
            raise ValueError('use short literal evidence terms')
        if not self.name or any(not q or len(q)>160 or ',' in q or q.startswith('-') or any(ord(c)<32 for c in q)
                                for q in self.queries):
            raise ValueError('invalid bounded search phrase')
        return self


class Plan(Record):
    question: str=Field(min_length=1,max_length=500)
    angles: list[Angle]=Field(min_length=1,max_length=6)
    platforms: list[collect.Platform]=Field(default_factory=list,max_length=7)
    api_search_sources: list[Literal['youtube','reddit']]=Field(default_factory=list,max_length=2)
    reddit_communities: Optional[list[str]]=Field(default=None,max_length=8)
    use_configured_sources: bool=False
    index_sources: list[str]=Field(default_factory=list,max_length=20)
    after: Optional[str]=None
    before: Optional[str]=None
    max_age_days: Optional[int]=Field(default=None,ge=1,le=36500)
    max_discovery: int=Field(default=20,ge=1,le=48)
    max_details: int=Field(default=5,ge=0,le=12)
    comments: int=Field(default=5,ge=0,le=10)
    media: bool=False
    auto_transcribe: bool=False
    max_job_hours: int=Field(default=12,ge=1,le=48)

    @model_validator(mode='after')
    def validate_plan(self):
        if len({a.name for a in self.angles})!=len(self.angles):
            raise ValueError('use unique angle names')
        self.platforms=list(dict.fromkeys(self.platforms))
        # Keep omission distinct from an explicit empty list when selecting defaults.
        object.__setattr__(self,'api_search_sources',list(dict.fromkeys(self.api_search_sources)))
        if self.reddit_communities is not None:
            self.reddit_communities=list(dict.fromkeys(reddit.community_name(c) for c in self.reddit_communities))
        if self.use_configured_sources and (self.platforms or self.reddit_communities is not None):
            raise ValueError('choose explicit sources or use_configured_sources, not both')
        if any(not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}',s) for s in self.index_sources):
            raise ValueError('invalid indexed source name')
        a,b=relevance.timestamp(self.after),relevance.timestamp(self.before)
        if (self.after and a is None) or (self.before and b is None) or (a is not None and b is not None and a>b):
            raise ValueError('invalid research time window')
        if self.auto_transcribe and not self.media:
            raise ValueError('auto_transcribe requires media')
        return self


def _task(db,job,p,kind,facet,spec,rank,due):
    db.execute('''INSERT OR IGNORE INTO research_tasks(job,platform,kind,facet,spec,priority,due)
                  VALUES(?,?,?,?,?,?,?)''',(job,p,kind,facet,dump(spec),rank,due))


def _unscheduled_sources(plan,tasks):
    if any(t['kind'] in ('creator','thread') for t in tasks):
        return []  # Dedicated monitor, not a discovery plan.
    requested=[('discover',p,None) for p in plan.get('platforms',[])]+\
              [('reddit','reddit',p) for p in (plan.get('reddit_communities') or [])]+\
              [('api_search',p+'-api',None) for p in plan.get('api_search_sources',[])]
    present={(t['kind'],t['platform'],json.loads(t['spec']).get('community') if t['kind']=='reddit' else None) for t in tasks}
    return [{'kind':kind,'platform':p,**({'community':c} if c else {}),'reason':'discovery_budget_exhausted'}
            for kind,p,c in requested if (kind,p,c) not in present]


def _new(db,plan,platforms,current,*,monitor=None,special=None):
    job=secrets.token_hex(16)
    db.execute('INSERT INTO research_jobs(id,plan,created,state,monitor) VALUES(?,?,?,?,?)',(job,dump(plan),current,'queued',monitor))
    if special:
        _task(db,job,special['platform'],special['kind'],'watch',special,100,current)
    else:
        # Give each requested source an initial opportunity before repeating angles.
        lanes=[('mc',p) for p in platforms]+[('community',p) for p in plan.get('reddit_communities',[])]+[('api',p) for p in plan.get('api_search_sources',[])]
        reserve=min(8,plan['max_discovery']//3,max(0,plan['max_discovery']-len(lanes)))
        count=0
        for query_idx in range(4):
            for i,angle in enumerate(plan['angles']):
                for lane_idx,(kind,p) in enumerate(lanes):
                    if count>=plan['max_discovery']-reserve:
                        break
                    if query_idx>=len(angle['queries']):
                        continue
                    if kind=='community':
                        if i or query_idx:
                            continue
                        _task(db,job,'reddit','reddit',angle['name'],{'community':p},105-lane_idx,current)
                    elif kind=='api':
                        _task(db,job,p+'-api','api_search',angle['name'],{'query':angle['queries'][query_idx]},105-lane_idx-3*query_idx,current)
                    else:
                        _task(db,job,p,'discover',angle['name'],{'query':angle['queries'][query_idx],
                              'latest':False,'page':1},105-lane_idx-3*query_idx,current)
                    count+=1
    return job


def _plan(cfg,plan,*,rolling=False):
    data=plan.model_dump()
    explicit=bool(plan.platforms or plan.reddit_communities or plan.api_search_sources)
    data['platforms']=list(cfg.live_search_platforms) if cfg and plan.use_configured_sources else plan.platforms
    data['reddit_communities']=(plan.reddit_communities if plan.reddit_communities is not None else
        [c.lower() for c in cfg.reddit_communities] if cfg and plan.use_configured_sources else [])
    if plan.use_configured_sources and 'api_search_sources' not in plan.model_fields_set:
        data['api_search_sources']=[p for p in API_SEARCH if configured(p)]
    data['restrict_index_to_platforms']=explicit
    data['index_only']=not (data['platforms'] or data['reddit_communities'] or data['api_search_sources'])
    if not rolling:
        data=_at_time(data,time.time())
    return data


def _at_time(data,current):
    data=dict(data)
    if data.get('max_age_days'):
        cutoff=current-data['max_age_days']*86400
        explicit=relevance.timestamp(data.get('after'))
        data['after']=datetime.fromtimestamp(max(cutoff,explicit) if explicit is not None else cutoff,timezone.utc).isoformat()
    return data


def _reddit_allowed(cfg,communities):
    return set(communities)<={c.lower() for c in cfg.reddit_communities} if cfg else not communities


def start(store,cfg,plan):
    data=_plan(cfg,plan)
    if plan.platforms and not cfg:
        return {'status':'not_configured','reason':'live_platforms_require_collector_config'}
    if not _reddit_allowed(cfg,data['reddit_communities']):
        return {'status':'not_configured','reason':'reddit_community_not_enabled'}
    selection={'index_only':data['index_only'],
               'selected_sources':{k:data[k] for k in ('platforms','api_search_sources','reddit_communities')},
               **({'live_source_gap':'no_configured_search_source'} if data['index_only'] and plan.use_configured_sources else {})}
    with store.connect(write=True) as db:
        for row in db.execute("SELECT id,plan FROM research_jobs WHERE state='queued' AND monitor IS NULL"):
            if row['plan']==dump(data):
                return {'status':'queued','job_id':row['id'],'reused':True,**selection}
        if db.execute("SELECT count(*) FROM research_jobs WHERE state='queued'").fetchone()[0]>=MAX_ACTIVE:
            return {'status':'queue_full'}
        job=_new(db,data,data['platforms'],time.time())
    return {'status':'queued','job_id':job,'reused':False,**selection}

def queue_item_evidence(store,cfg,ref,comments,transcribe,start,seconds,language):
    from .media import speech_assets
    item=store.item(ref,None)
    if item['status']!='ok':
        return {'status':item['status'],'item_ref':ref}
    if not comments and not transcribe:
        return {'status':'invalid','reason':'request_comments_or_transcription'}
    if transcribe and (not cfg or not cfg.speech):
        return {'status':'not_configured','reason':'local_transcription_not_configured'}
    assets,reason=speech_assets(store,ref) if transcribe else ([],None)
    platform=item['source'].removeprefix('mediacrawler-')
    unavailable=reason in ('author_download_disabled','browser_stream_requires_authorized_local_file')
    refresh=bool(comments or (transcribe and not assets and not unavailable))
    if transcribe and unavailable and not comments:
        return {'status':'transcription_unavailable','reason':reason,'item_ref':ref}
    if refresh and (not cfg or item['source']!='mediacrawler-'+platform or
                    platform not in cfg.detail_platforms or platform=='xhs'):
        return {'status':'unsupported','reason':'use_retained_media_or_a_supported_detail_source'}
    if transcribe and refresh and not assets and not unavailable:
        if platform not in ('bili','dy','ks','wb'):
            return {'status':'unsupported','reason':'platform_has_no_native_media_retention'}
        if not cfg.media or not (cfg.media.selected(platform)&({'audio','video'} if platform=='bili' else {'video'})):
            return {'status':'not_configured','reason':'configure_media_retention_for_platform'}
    plan=Plan(question='Evidence for one indexed item',angles=[Angle(name='evidence',queries=['evidence'])],
              max_discovery=1,max_details=0).model_dump()
    spec={'kind':'item_evidence','platform':platform if refresh else 'local-media','item_ref':ref,
          'start':start,'seconds':seconds,'language':language,'comments':comments,'transcribe':transcribe,
          'refresh':refresh}
    plan.update(item_evidence=spec,index_only=not refresh,reddit_communities=[])
    with store.connect(write=True) as db:
        old=db.execute("SELECT id FROM research_jobs WHERE state='queued' AND plan=?",(dump(plan),)).fetchone()
        if old:
            return {'status':'queued','job_id':old['id'],'item_ref':ref,'reused':True}
        if db.execute("SELECT count(*) FROM research_jobs WHERE state='queued'").fetchone()[0]>=MAX_ACTIVE:
            return {'status':'queue_full'}
        job=_new(db,plan,[],time.time(),special=spec)
        db.execute("UPDATE research_jobs SET seeded=1 WHERE id=?",(job,))
    return {'status':'queued','job_id':job,'item_ref':ref,'reused':False}


def selector(platform,value):
    value=value.strip()
    if not value or len(value)>1000 or any(c.isspace() or ord(c)<32 for c in value):
        return None
    if platform=='bili':
        if m:=re.fullmatch(r'https://space\.bilibili\.com/(\d{1,20})(?:/(?:video)?)?(?:\?[^#\s]*)?',value):
            value=m[1]
        if re.fullmatch(r'\d{1,20}',value):
            return value
    if platform=='tieba':
        u=urlsplit(value)
        if (u.scheme=='https' and u.netloc=='tieba.baidu.com' and u.path in ('/home/main','/home/main/')
                and re.fullmatch(r'id=[A-Za-z0-9_-]{1,200}',u.query)):
            return 'https://tieba.baidu.com/home/main?'+u.query
    if platform in ('wb','zhihu','dy','xhs','ks'):
        site,prefix,pattern={
            'wb':('weibo.com','/u/',r'\d{1,20}'),
            'zhihu':('zhihu.com','/people/',r'[A-Za-z0-9_-]{1,120}'),
            'dy':('douyin.com','/user/',r'[A-Za-z0-9_-]{10,160}'),
            'xhs':('xiaohongshu.com','/user/profile/',r'[0-9a-f]{24}'),
            'ks':('kuaishou.com','/profile/',r'[A-Za-z0-9_-]{3,120}'),
        }[platform]
        if '://' in value:
            u=urlsplit(value)
            hosts={site,'www.'+site}
            if platform=='wb':
                hosts.add('m.weibo.cn')
            path=u.path.rstrip('/')
            if platform=='zhihu' and path.endswith('/answers'):
                path=path[:-8]
            if u.scheme!='https' or u.netloc not in hosts or not path.startswith(prefix):
                return None
            value=path[len(prefix):]
        if re.fullmatch(pattern,value):
            return 'https://www.zhihu.com/people/'+value if platform=='zhihu' else value
    return None


def monitor(store,cfg,*,plan=None,platform=None,creator=None,thread=None,author_id=None,creator_only=False,
            interval=3600,community=None):
    if not 3600<=interval<=604800:
        return {'status':'invalid_interval'}
    special=None
    if community is not None:
        community=reddit.community_name(community)
        if not _reddit_allowed(cfg,[community]):
            return {'status':'not_configured','reason':'reddit_community_not_enabled'}
        special={'kind':'reddit','platform':'reddit','community':community,'all_entries':True}
        data=Plan(question='r/'+community,angles=[Angle(name='watch',queries=['watch'])],max_details=0).model_dump()
        data['platforms']=[]
    elif plan is None:
        if thread:
            item=store.item(thread,None)
            youtube_thread=item.get('source')=='youtube-search'
            platform='youtube-api' if youtube_thread else item.get('source','').removeprefix('mediacrawler-')
            if platform=='xhs':
                return {'status':'unsupported','reason':'xhs_access_parameters_not_retained_for_monitoring'}
            if item['status']!='ok' or (not youtube_thread and (not cfg or platform not in cfg.detail_platforms)):
                return {'status':'unsupported','reason':'use an indexed thread from a detail-enabled platform'}
            special={'kind':'thread','platform':platform,'item_ref':thread,'author_id':author_id,'creator_only':creator_only}
        else:
            ident=selector(platform,creator or '')
            if not cfg or platform not in cfg.live_search_platforms or platform not in CREATOR_SCOPES or not ident:
                return {'status':'unsupported','reason':'provide a canonical profile URL or native stable ID for an enabled platform'}
            special={'kind':'creator','platform':platform,'selector':ident,'scope':CREATOR_SCOPES[platform]}
        data=Plan(question='monitor',angles=[Angle(name='watch',queries=['watch'])],max_details=0).model_dump()
        data['platforms']=[platform]
    else:
        data=_plan(cfg,plan,rolling=True)
        if not _reddit_allowed(cfg,data['reddit_communities']):
            return {'status':'not_configured','reason':'reddit_community_not_enabled'}
        if not data['platforms'] and not data['reddit_communities'] and not data.get('api_search_sources'):
            return {'status':'not_configured','reason':'topic_monitor_requires_a_live_source'}
    saved=dump({'plan':data,'special':special,'rolling_window':True})
    current=time.time()
    with store.connect(write=True) as db:
        reuse=db.execute('SELECT id FROM research_monitors WHERE plan=? AND interval=? AND enabled=1',(saved,interval)).fetchone()
        if reuse:
            return {'status':'scheduled','monitor_id':reuse['id'],'reused':True}
        if db.execute('SELECT count(*) FROM research_monitors WHERE enabled=1').fetchone()[0]>=20:
            return {'status':'monitor_limit'}
        ident=secrets.token_hex(16)
        db.execute('INSERT INTO research_monitors(id,plan,interval,next_at,created) VALUES(?,?,?,?,?)',(ident,saved,interval,current,current))
    return {'status':'scheduled','monitor_id':ident,'reused':False}


def _compact(result):
    return {k:v for k,v in result.items() if k in {'status','reason','http_status','failure_kind','next_action','retry_after_seconds',
            'posts_observed','comments_observed','comment_sample_exported','has_more','scope','upstream_rows_seen',
            'sample_post_cap','media_state','media_policy_reason','media_scope','media','not_covered','reused_recent_sample',
            'sorted_by','fresh_window','export_probe','export_error_type','partial_export_probe','session_label','session_scope',
            'export_row_counts','posts_indexable','comments_indexed_in_sample','httpx_count_accuracy','non_httpx_stack',
            'item_ref','snapshot_ref','start_seconds','seconds','reused'}}


def _add(db,job,plan,facet,rows,query,*,cache=False,session_label=None,session_scope=None):
    angle=next((a for a in plan['angles'] if a['name']==facet),None)
    if not angle:
        return Counter()
    tally=Counter()
    seen_keys=set()
    known=db.execute('SELECT count(*) FROM research_leads WHERE job=?',(job,)).fetchone()[0]
    for item in rows[:40]:
        ref=item['item_ref']
        if not db.execute('SELECT 1 FROM items WHERE ref=? AND withdrawn=0',(ref,)).fetchone():
            continue
        old=db.execute('SELECT data FROM research_leads WHERE job=? AND ref=?',(job,ref)).fetchone()
        body=item.get('body_preview') or ' '.join(h['excerpt'] for h in item.get('matches',[]) if h['section']!='title')
        if not body and old:
            body=json.loads(old['data']).get('body_preview')
        candidate={k:item.get(k) for k in ('item_ref','snapshot_ref','source','url','title','author_id','published_at')}
        candidate['body_preview']=(body or '')[:600]
        grade=relevance.assess(candidate,angle['queries'],angle['name'],after=relevance.timestamp(plan.get('after')),
                               before=relevance.timestamp(plan.get('before')))
        tally[grade['label']]+=1
        keys={(i,k) for i,k in enumerate(relevance.similarity_keys(candidate)) if k}
        if seen_keys & keys:
            tally['possible_duplicates']+=1
        seen_keys.update(keys)
        if grade['time_scope']=='outside':
            tally['outside_window']+=1
        if grade['label'] in ('promo_likely','off_topic') or grade['time_scope']=='outside':
            tally['low_quality_or_outside']+=1
        if not old and known>=MAX_ROWS:
            continue
        prior=json.loads(old['data']) if old else {}
        origins=prior.get('origins',[])
        origin={'facet':facet,'query':query,'cached':cache}
        if session_scope:
            origin.update(session_label=session_label,session_scope=session_scope)
        if origin not in origins and len(origins)<16:
            origins.append(origin)
        if (prior.get('snapshot_ref')==candidate['snapshot_ref']
                and prior.get('quality',{}).get('score',-999)>grade['score']):
            grade=prior['quality']
        candidate.update(quality=grade,facets=sorted(set(prior.get('facets',[])+[facet])),origins=origins,
                         evidence_state=prior.get('evidence_state','lead'))
        # Index hits carry directly citeable evidence matches, including local speech/OCR.
        if item.get('matches') or prior.get('matches'):
            candidate['matches']=([dict(hit,snapshot_ref=item['snapshot_ref']) for hit in item['matches']]
                                  if item.get('matches') else prior['matches'])[:6]
        db.execute('INSERT OR REPLACE INTO research_leads VALUES(?,?,?)',(job,ref,dump(candidate)))
        known+=not old
    return tally


def _angle_review(db,angle,leads,plan):
    """Return passages to inspect. A matching quote can also contradict the question."""
    rows=[r for r in leads if angle['name'] in r['facets']]
    sections=angle.get('evidence_sections',['body','comments','transcript','image_text','visual'])
    eligible=[]
    after,before=relevance.timestamp(plan.get('after')),relevance.timestamp(plan.get('before'))
    for lead in rows:
        grade=relevance.assess(lead,angle['queries'],angle['name'],after=after,before=before)
        if 'comments' in sections:
            # A recent reply can belong to an old or undated post. Check dates
            # against the actual evidence row below.
            grade['time_scope']='unknown'
        elif grade['time_scope']=='unknown' and (after is not None or before is not None):
            continue
        eligible.append({**lead,'quality':grade})
    sample=relevance.shortlist(eligible,21)
    terms=angle.get('evidence_terms') or angle['queries']
    terms=[fold(word) for word in terms]
    citations=[]
    authors=set()
    sources=set()
    for lead in sample[:20]:
        passages=db.execute("""SELECT section,data FROM evidence WHERE seq=? AND section IN
            (SELECT value FROM json_each(?)) AND EXISTS
            (SELECT 1 FROM json_each(?) terms WHERE instr(search_key,terms.value)>0)
            ORDER BY section,pos""",(lead['snapshot_ref'],dump(sections),dump(terms)))
        for passage in passages:
            ev=json.loads(passage['data'])
            normalized=fold(ev['text'].strip())
            term=next((word for word in terms if word in normalized),None)
            if not term or normalized==fold((lead.get('title') or '').strip()):
                continue
            excerpt=Store.excerpt(ev['text'],term)
            if angle.get('trade_signal'):
                signal=next((s for s in trade.extract(ev['text']) if s['signal_type']==angle['trade_signal']
                    and any(word in fold(s['context']) for word in terms)),None)
                if not signal:
                    continue
                term=next(word for word in terms if word in fold(signal['context']))
                excerpt=Store.excerpt(signal['context'],term)
            comment=passage['section']=='comments'
            date=ev.get('published_at') if comment else lead.get('published_at')
            stamp=relevance.timestamp(date)
            if ((after is not None and (stamp is None or stamp<after))
                    or (before is not None and (stamp is None or stamp>=before))):
                continue
            author=ev.get('author_id') if comment else lead.get('author_id')
            if author:
                authors.add((lead['source'],author))
            sources.add(lead['source'])
            citations.append({'item_ref':lead['item_ref'],'snapshot_ref':lead['snapshot_ref'],
                'source':lead['source'],'url':lead['url'],'section':passage['section'],'evidence_id':ev['id'],
                'origin':ev['origin'],'excerpt':excerpt,'matched_term':term,
                'published_at':date,**{k:ev[k] for k in ('start_ms','end_ms','image_number','asset_id') if k in ev}})
            break
    gaps=[]
    if not citations:
        gaps.append('no_matching_passage_in_reviewed_sample')
    if len(authors)<2:
        gaps.append('fewer_than_two_known_source_local_authors')
    if len(sources)<2:
        gaps.append('fewer_than_two_index_sources')
    if len(sample)>20:
        gaps.append('candidate_review_capped')
    return {'angle':angle['name'],'state':'passages_to_verify' if citations else 'insufficient_evidence',
            'action':'verify_context_and_attribution' if citations else 'seek_missing_evidence',
            'candidate_count':len(rows),'reviewed_posts':min(len(sample),20),'posts_with_passage':len(citations),
            'known_source_local_authors':len(authors),'index_sources':sorted(sources),'gaps':gaps,
            'terms':terms,'sections':sections,'trade_signal':angle.get('trade_signal'),'citations':citations[:4]}


def _schedule_evidence_query(db,t,job,plan,result,current):
    if (job['monitor'] or t['kind'] not in ('discover','api_search') or
            result['status'] not in ('ok','partial') or result.get('reason') or
            (result['status']=='partial' and result.get('posts_observed') is None)):
        return False
    angle=next(a for a in plan['angles'] if a['name']==t['facet'])
    if not angle.get('evidence_terms'):
        return False
    tasks=db.execute("""SELECT platform,facet,spec FROM research_tasks WHERE job=?
        AND kind IN ('discover','api_search','reddit','xhs_evidence')""",(job['id'],)).fetchall()
    if len(tasks)>=plan['max_discovery']:
        return False
    specs=[json.loads(row['spec']) for row in tasks if row['facet']==t['facet']]
    if any(spec.get('adaptive')=='evidence_gap' for spec in specs):
        return False
    leads=[json.loads(row[0]) for row in db.execute("""SELECT l.data FROM research_leads l
        JOIN items i ON i.ref=l.ref AND i.withdrawn=0 WHERE l.job=?""",(job['id'],))]
    review=_angle_review(db,angle,leads,plan)
    if review['known_source_local_authors']>=2:
        return False
    used={fold(spec.get('query','')) for spec in specs}
    base=angle['queries'][0]
    signal_queries={'offer':'报价','claimed_transaction':'成交价','asking_quote':'求报价','platform_rule':'平台规则'}
    terms=list(angle['evidence_terms'])
    if angle.get('trade_signal') and not base.isascii():
        terms.insert(0,signal_queries[angle['trade_signal']])
    for term in terms:
        query=f'{base} {term}'
        if term in fold(base) or len(query)>160 or fold(query) in used:
            continue
        spec={'query':query,'adaptive':'evidence_gap','page':1}
        if t['kind']=='discover':
            spec['latest']=False
        _task(db,job['id'],t['platform'],t['kind'],t['facet'],spec,81,current)
        return True
    return False


def _adapt(db,task,plan,spec,tally,result,current):
    if task['kind']!='discover' or result.get('posts_observed') is None:
        return
    job,p,facet=task['job'],task['platform'],task['facet']
    old=db.execute("SELECT spec,facet,platform FROM research_tasks WHERE job=? AND kind='discover'",(job,)).fetchall()
    discovery_count=db.execute("SELECT count(*) FROM research_tasks WHERE job=? AND kind IN ('discover','reddit','api_search','xhs_evidence')",(job,)).fetchone()[0]
    if discovery_count>=plan['max_discovery']:
        return
    prior=[json.loads(row['spec']) for row in old if row['facet']==facet and row['platform']==p]
    if sum(bool(row.get('adaptive')) for row in prior)>=2:
        return
    total=result['posts_observed']
    low=tally['low_quality_or_outside']
    sparse=(total<3 or tally['promising']==0 or low>=max(2,total*.5)
            or tally['possible_duplicates']>=max(2,total*.5))
    spec=None
    original=next(a for a in plan['angles'] if a['name']==facet)
    if sparse:
        word=relevance.fallback(original['queries'][0],original['kind'],{row['query'] for row in prior},
                                promo=tally['promo_likely']>0)
        if word:
            spec={'query':word,'latest':p in collect.NATIVE_LATEST,'page':1,'adaptive':'quality_gap'}
    if spec is None and p in collect.PAGE_SEARCH and (result.get('has_more') or (p!='bili' and total>=5)):
        queried={row['page'] for row in prior if row['query']==original['queries'][0] and not row['latest']}
        next_page=next((v for v in range(2,6 if p=='bili' else 4) if v not in queried),None)
        if next_page:
            spec={'query':original['queries'][0],'latest':False,'page':next_page,'adaptive':'next_page'}
    if spec:
        _task(db,job,p,'discover',facet,spec,75,current)
    elif not sparse and p in collect.NATIVE_LATEST and not any(row['latest'] for row in prior):
        _task(db,job,p,'discover',facet,{'query':original['queries'][0],'latest':True,'page':1,'adaptive':'recency'},70,current)


def _adapt_api(db,task,job,plan,spec,result,current,tally):
    # Monitor cycles intentionally use only their first page: an older page is
    # not evidence of a newly published post. Each page costs a discovery slot.
    if result.get('status')!='ok':
        return None
    if job['monitor']:
        return 'monitor_first_page_only' if result.get('next_page_token') else None
    count=db.execute("SELECT count(*) FROM research_tasks WHERE job=? AND kind IN ('discover','reddit','api_search','xhs_evidence')",(job['id'],)).fetchone()[0]
    if count>=plan['max_discovery']:
        return 'discovery_budget_exhausted'
    prior=[json.loads(r['spec']) for r in db.execute("SELECT spec FROM research_tasks WHERE job=? AND kind='api_search' AND platform=? AND facet=?",(job['id'],task['platform'],task['facet']))]
    total=result.get('posts_observed') or 0
    low=tally['low_quality_or_outside']
    if total>=2 and low>=total*.5 and not any(p.get('adaptive')=='quality_gap' for p in prior):
        angle=next(a for a in plan['angles'] if a['name']==task['facet'])
        query=relevance.fallback(angle['queries'][0],angle['kind'],{p['query'] for p in prior},
                                 promo=tally['promo_likely']>0)
        if query:
            _task(db,job['id'],task['platform'],'api_search',task['facet'],
                  {'query':query,'page':1,'adaptive':'quality_gap'},75,current)
            return 'quality_followup_scheduled'
    token=result.get('next_page_token')
    if not token:
        return None
    prior=[p for p in prior if p['query']==spec['query']]
    if len(prior)>=3:
        return 'page_limit_reached'
    if token in {p.get('page_token') for p in prior}:
        return 'repeated_page_cursor'
    _task(db,job['id'],task['platform'],'api_search',task['facet'],
          {'query':spec['query'],'page_token':token,'page':len(prior)+1,'adaptive':'next_page'},70,current)
    return 'next_page_scheduled'


def _execute(store,cfg,t,job,spec):
    p=t['platform']
    if t['kind']=='item_evidence':
        from .media import speech_assets
        assets,reason=speech_assets(store,spec['item_ref']) if spec['transcribe'] else ([],None)
        if spec['refresh']:
            return collect.fetch_detail(store,cfg,spec['item_ref'],spec['comments'],False,
                spec['transcribe'] and not assets and reason not in (
                    'author_download_disabled','browser_stream_requires_authorized_local_file'),background=True)
        return {'status':'ok'}
    if t['kind']=='api_search':
        if p=='youtube-api':
            from .youtube import search
        elif p=='reddit-api':
            from .reddit_search import search
        else:
            return {'status':'unsupported','reason':'unknown_api_source'}
        options={}
        if spec.get('page_token'):
            options['page_token']=spec['page_token']
        if job['monitor']:
            options['order' if p=='youtube-api' else 'sort']='date' if p=='youtube-api' else 'new'
        return search(store,spec['query'],20,**options)
    if t['kind']=='reddit':
        if not _reddit_allowed(cfg,[spec['community'].lower()]):
            return {'status':'not_configured','reason':'reddit_community_not_enabled'}
        return reddit_sample(store,spec['community'])
    if t['kind']=='youtube_comments':
        from .youtube import comments
        return comments(store,spec['item_ref'],spec['comments'])
    if t['kind']=='thread' and p=='youtube-api':
        from .youtube import comments
        return comments(store,spec['item_ref'],20)
    if not cfg:
        return {'status':'not_configured','reason':'collector_config_missing'}
    if t['kind']=='xhs_evidence':
        return collect.xhs_search_evidence(store,cfg,spec['query'],spec['comments'],spec['media'],background=True)
    if t['kind']=='discover':
        return collect.live_search(store,cfg,p,spec['query'],20,spec['latest'],None,page=spec['page'],
                                   background=True)
    if t['kind']=='creator':
        return collect.creator_sample(store,cfg,p,spec['selector'])
    if t['kind'] in ('detail','thread'):
        if t['kind']=='detail':
            from .media import manifest
            saved=store.item(spec['item_ref'],None)
            if saved['status']=='ok':
                coverage=saved['coverage']
                body=coverage['body']
                comment=coverage['comments']
                seen_stamp=relevance.timestamp(saved['observed_at'])
                retained=any(a['state']=='local_file' and a['kind'] in ('image','video','audio')
                             for a in manifest(store,spec['item_ref'])['assets']) if spec.get('media') else True
                if (seen_stamp is not None and time.time()-seen_stamp<3600 and body['deliverable_count']
                        and body.get('reason')=='text fields available in export' and retained
                        and (not spec['comments'] or comment['deliverable_count']>=spec['comments'])):
                    return {'status':'ok','posts_observed':1,'item':saved,'reused_recent_sample':True,
                            'scope':'previously_indexed_evidence'}
        return collect.fetch_detail(store,cfg,spec['item_ref'],spec.get('comments',10),True if t['kind']=='thread' else False,
                                    spec.get('media',False),background=True)
    if t['kind']=='transcribe':
        from .media import transcribe_window
        return transcribe_window(store,cfg,spec['item_ref'],spec['asset_id'],spec['start'],spec['seconds'],
                                 language=spec.get('language'))
    return {'status':'unsupported','reason':'unknown_task_type'}


def _cached_execute(store,cfg,t,job,spec):
    if not cfg or t['kind'] not in ('discover','creator') or t['platform'] not in cfg.live_search_platforms:
        return _execute(store,cfg,t,job,spec)
    key=hashlib.sha256(dump([cfg.checkout,cfg.require_saved_login,cfg.session_labels.get(t['platform']),t['platform'],t['kind'],
                             {k:v for k,v in spec.items() if k!='adaptive'}]).encode()).hexdigest()
    current=time.time()
    with store.connect() as db:
        known=db.execute('SELECT result FROM research_samples WHERE key=? AND expires>?',(key,current)).fetchone()
    if known:
        result=json.loads(known['result'])
        if all(store.item(x['item_ref'],None)['status']=='ok' for x in result.get('items',[])):
            return {**result,'reused_recent_sample':True}
    result=_execute(store,cfg,t,job,spec)
    if result['status'] in ('ok','partial') and not result.get('reason') and result.get('posts_observed') is not None:
        with store.connect(write=True) as db:
            db.execute('DELETE FROM research_samples WHERE expires<=?',(current,))
            refs=[item.get('item_ref') for item in result.get('items',[]) if item.get('item_ref')]
            if all(db.execute('SELECT 1 FROM items WHERE ref=? AND withdrawn=0',(ref,)).fetchone() for ref in refs):
                db.execute('INSERT OR REPLACE INTO research_samples VALUES(?,?,?)',(key,current+600,dump(result)))
    return result


def _claim(store,current,slots=2,*,api_only=False,job_ids=None):
    if job_ids is not None and not job_ids:
        return []
    selection=(' AND t.job IN ('+','.join('?' for _ in job_ids)+')') if job_ids is not None else ''
    with store.connect(write=True) as db:
        # Owner process/OS lock protects one DB; recovery waits out the previous lease.
        db.execute("UPDATE research_tasks SET status='pending',lease=NULL WHERE status='running' AND due<=?",(current,))
        rows=db.execute(f'''SELECT t.* FROM research_tasks t JOIN research_jobs j ON j.id=t.job
                           WHERE t.status='pending' AND t.due<=? AND j.state='queued'
                           AND (?=0 OR NOT EXISTS (SELECT 1 FROM research_tasks other WHERE other.job=j.id
                                AND other.platform NOT IN ('youtube-api','reddit-api','local-media')))
                           {selection}
                           ORDER BY t.priority DESC,t.due,t.id LIMIT 120''',(current,int(api_only),*(job_ids or ()))).fetchall()
        claimed=[]
        platforms=set()
        for row in rows:
            lane='reddit' if row['platform'] in ('reddit','reddit-api') else row['platform']
            if lane in platforms:
                continue
            token=secrets.token_hex(12)
            db.execute("UPDATE research_tasks SET status='running',due=?,lease=? WHERE id=?",
                       (current+LEASE_SECONDS,token,row['id']))
            db.execute('UPDATE research_jobs SET started=coalesce(started,?) WHERE id=?',(current,row['job']))
            db.execute('''UPDATE research_monitors SET last_attempt_at=? WHERE id=(
                          SELECT monitor FROM research_jobs WHERE id=?)''',(current,row['job']))
            claimed.append({**dict(row),'lease':token})
            platforms.add(lane)
            if len(claimed)==slots:
                break
        return claimed


def _read_entries(store,ref,section,limit=80,*,snapshot=None,ids=None):
    with store.connect() as db:
        row,status=store.revision(db,ref,snapshot)
        if status!='ok':
            return []
        where,args=('',[]) if ids is None else (" AND json_extract(data,'$.id') IN (SELECT value FROM json_each(?))",[dump(ids)])
        return [json.loads(x[0]) for x in db.execute(
            'SELECT data FROM evidence WHERE seq=? AND section=?'+where+' ORDER BY pos LIMIT ?',
            (row['seq'],section,*args,limit))]


def _signature(rows):
    return hashlib.sha256(dump(rows).encode()).hexdigest()


def _post_observations(store,items):
    result=[]
    for row in items:
        saved=store.item(row['item_ref'],row.get('snapshot_ref'))
        if saved['status']!='ok':
            continue
        item={**row,**{k:saved.get(k) for k in ('title','published_at','snapshot_ref','url')}}
        item.update(observed_title=row.get('title'),observed_preview=row.get('body_preview'),
                    observation_scope='returned_listing_fields')
        result.append((item['item_ref'],_signature([item['observed_title'],item['observed_preview']]),
                       item,relevance.timestamp(item.get('published_at'))))
    return result


def _thread_observations(store,ref,*,author_id=None,creator_only=False,ids=None):
    item=store.item(ref,None)
    return [(row['id'],_signature([row.get('text'),row.get('parent_id')]),
             {**{k:row[k] for k in ('id','parent_id','is_creator','author_id','published_at','url') if k in row},
              'item_ref':ref,'url':row.get('url') or item.get('url'),'snapshot_ref':item.get('snapshot_ref'),
              'excerpt':row.get('text','')[:500]},relevance.timestamp(row.get('published_at')))
             for row in _read_entries(store,ref,'comments',snapshot=item.get('snapshot_ref'),ids=ids)
             if isinstance(row.get('id'),str) and row['id'].strip()
             and (not author_id or row.get('author_id')==author_id) and (not creator_only or row.get('is_creator') is True)]


def _event(db,monitor,job,kind,payload):
    db.execute('INSERT INTO research_monitor_events(monitor,job,kind,payload) VALUES(?,?,?,?)',
               (monitor,job,kind,dump(payload)))


def _observe(db,monitor,job,lane,items,*,comments=False,verified=True):
    prior=db.execute('SELECT newest FROM research_monitor_lanes WHERE monitor=? AND lane=?',(monitor,lane)).fetchone()
    if not prior and not verified:
        return 0
    newest=prior['newest'] if prior else None
    stamps=[stamp for _,_,_,stamp in items if stamp is not None]
    cutoff=max(stamps+([newest] if newest is not None else []),default=None)
    db.execute('INSERT OR REPLACE INTO research_monitor_lanes VALUES(?,?,?)',(monitor,lane,cutoff))
    count=0
    for ref,sig,data,stamp in items:
        item_ref=data.get('item_ref')
        if item_ref and not db.execute('SELECT 1 FROM items WHERE ref=? AND withdrawn=0',(item_ref,)).fetchone():
            continue
        old=db.execute('SELECT signature FROM research_monitor_seen WHERE monitor=? AND lane=? AND ref=?',
                       (monitor,lane,ref)).fetchone()
        # A lane opened in this cycle must not consume another lane's event.
        globally_seen=db.execute('''SELECT 1 FROM research_monitor_seen s
            WHERE s.monitor=? AND s.ref=? AND s.signature=? AND NOT EXISTS (
              SELECT 1 FROM research_monitor_events e WHERE e.monitor=s.monitor
              AND e.job=? AND e.kind='baseline' AND json_extract(e.payload,'$.lane')=s.lane
            )''',(monitor,ref,sig,job)).fetchone()
        db.execute('INSERT OR REPLACE INTO research_monitor_seen VALUES(?,?,?,?)',(monitor,lane,ref,sig))
        if not prior or globally_seen or old and old['signature']==sig:
            continue
        if old:
            kind='comment_edited' if comments else 'post_changed'
        else:
            kind=('new_comment' if comments else 'new_post') if stamp is not None and (newest is None or stamp>=newest) else (
                'comment_discovered' if comments else 'post_discovered')
        _event(db,monitor,job,kind,{'lane':lane,**data})
        count+=1
    if not prior:
        _event(db,monitor,job,'baseline',{'lane':lane,'observed':len(items),'complete_history':False})
    return count


def _save_result(store,t,job,result):
    current=time.time()
    plan=json.loads(job['plan'])
    spec=json.loads(t['spec'])
    state=result['status']
    if t['kind']=='thread' and state in ('ok','partial') and not result.get('reason') and not result.get('comment_sample_exported'):
        state='unverified_empty'
        result={**result,'status':state,'reason':'comment_sample_not_verified'}
    rows=result.get('items',result.get('candidates',[]))
    verified=state in ('ok','partial') and not result.get('reason') and result.get('posts_observed') is not None
    capture=bool(job['monitor']) and (verified or bool(rows) and t['kind']!='thread')
    observations={}
    if capture and t['kind'] in ('creator','discover','reddit','api_search'):
        angles=plan['angles'] if t['kind']=='reddit' else [a for a in plan['angles'] if a['name']==t['facet']]
        def in_scope(row):
            if t['kind']=='creator' or spec.get('all_entries'):
                return True
            for angle in angles:
                grade=relevance.assess(row,angle['queries'],angle['name'],
                    after=relevance.timestamp(plan.get('after')),before=relevance.timestamp(plan.get('before')))
                if grade['label'] not in ('promo_likely','off_topic') and grade['time_scope']!='outside':
                    return True
            return False
        observations=_post_observations(store,[r for r in rows if in_scope(r)])
    if capture and t['kind']=='thread':
        observations=_thread_observations(store,spec['item_ref'],author_id=spec.get('author_id'),
                                          creator_only=bool(spec.get('creator_only')),ids=result.get('comment_sample_ids'))
    details=_compact(result)
    speech_task=None
    if t['kind']=='item_evidence' and state in ('ok','partial') and not result.get('reason'):
        from .media import speech_assets
        gaps=[]
        if spec['comments'] and not result.get('comment_sample_exported'):
            gaps.append('comment_sample_not_verified')
        if spec['transcribe']:
            assets,reason=speech_assets(store,spec['item_ref'])
            if not assets:
                gaps.append(reason)
            else:
                speech_task={'item_ref':spec['item_ref'],'asset_id':assets[0]['evidence_id'],
                             'start':spec['start'],'seconds':spec['seconds'],'language':spec['language']}
        if gaps:
            details['evidence_gaps']=gaps
    if t['kind']=='xhs_evidence' and state in ('ok','partial'):
        evidence_gaps=[]
        if spec['comments'] and not result.get('comment_sample_exported'):
            evidence_gaps.append('comment_sample_not_verified')
        if spec['media'] and not any(result.get('media',{}).get('file_kinds',{}).values()):
            evidence_gaps.append('no_retained_media_file')
        if evidence_gaps:
            details['evidence_gaps']=evidence_gaps
    if t['kind']=='detail' and result.get('posts_observed') and result.get('item',{}).get('status')=='ok':
        coverage=result['item']['coverage']
        evidence_gaps=[]
        if not coverage['body']['deliverable_count'] or coverage['body'].get('reason')!='text fields available in export':
            evidence_gaps.append('fuller_post_text_unverified')
        if spec['comments']>coverage['comments']['deliverable_count']:
            evidence_gaps.append('fewer_comments_than_requested_in_visible_sample')
        if spec.get('media'):
            from .media import manifest
            if not any(a['state']=='local_file' and a['kind'] in ('image','video','audio')
                       for a in manifest(store,spec['item_ref'])['assets']):
                evidence_gaps.append('no_retained_media_file')
        if evidence_gaps:
            details['evidence_gaps']=evidence_gaps
    with store.connect(write=True) as db:
        row=db.execute('''SELECT j.state,t.status,t.lease FROM research_jobs j
                          JOIN research_tasks t ON t.job=j.id WHERE j.id=? AND t.id=?''',
                       (job['id'],t['id'])).fetchone()
        if not row or row['state']!='queued' or row['status']!='running' or row['lease']!=t['lease']:
            return
        if speech_task:
            _task(db,job['id'],'local-media','transcribe',t['facet'],speech_task,65,current)
        if job['monitor'] and (verified or result.get('started_at') or result.get('http_status')) and not result.get('reused_recent_sample'):
            db.execute("UPDATE research_monitors SET last_run_at=? WHERE id=?",(current,job['monitor']))
        tally=Counter()
        if rows and t['kind'] in ('discover','reddit','api_search','xhs_evidence') and not spec.get('all_entries'):
            for facet in ([a['name'] for a in plan['angles']] if t['kind']=='reddit' else [t['facet']]):
                tally.update(_add(db,job['id'],plan,facet,rows,spec.get('query') or spec.get('community'),
                                  cache=bool(result.get('reused_recent_sample')),session_label=result.get('session_label'),
                                  session_scope=result.get('session_scope')))
            details['quality_counts']=dict(tally)
        evidence_followup=_schedule_evidence_query(db,t,job,plan,result,current)
        if evidence_followup:
            details['followup']='evidence_gap_query_scheduled'
        elif t['kind']=='discover' and state in ('partial','ok') and not result.get('reason'):
            _adapt(db,t,plan,spec,tally,result,current)
        if t['kind']=='api_search' and not evidence_followup:
            pagination=_adapt_api(db,t,job,plan,spec,result,current,tally)
            if pagination:
                details['pagination']=pagination
        if capture:
            lane=(t['platform']+'/'+spec['community'].lower()) if t['kind']=='reddit' else t['platform']
            # Keep one baseline per query lane, so an adaptive query does not report old posts as news.
            lane+=':'+spec['query'] if t['kind'] in ('discover','api_search') else ''
            details['new_events']=_observe(db,job['monitor'],job['id'],lane,observations,
                                           comments=t['kind']=='thread',verified=verified)
        if t['kind']=='detail' and result.get('posts_observed'):
            lead=db.execute('SELECT data FROM research_leads WHERE job=? AND ref=?',(job['id'],spec['item_ref'])).fetchone()
            if lead:
                data=json.loads(lead['data'])
                data['evidence_state']='detail_observed'
                data['snapshot_ref']=result.get('item',{}).get('snapshot_ref',data['snapshot_ref'])
                db.execute('UPDATE research_leads SET data=? WHERE job=? AND ref=?',(dump(data),job['id'],spec['item_ref']))
            if plan['auto_transcribe'] and spec.get('media'):
                _audio_tasks(store,db,job['id'],spec['item_ref'],t['facet'],current)
        if t['kind']=='xhs_evidence' and rows:
            for item in rows:
                lead=db.execute('SELECT data FROM research_leads WHERE job=? AND ref=?',(job['id'],item['item_ref'])).fetchone()
                if lead:
                    data=json.loads(lead['data'])
                    data['snapshot_ref']=item['snapshot_ref']
                    if item['item_ref'] in result.get('comment_item_refs',[]):
                        data['evidence_state']='comments_sampled'
                    db.execute('UPDATE research_leads SET data=? WHERE job=? AND ref=?',(dump(data),job['id'],item['item_ref']))
        if t['kind']=='youtube_comments' and state=='ok':
            lead=db.execute('SELECT data FROM research_leads WHERE job=? AND ref=?',(job['id'],spec['item_ref'])).fetchone()
            if lead:
                data=json.loads(lead['data'])
                data['snapshot_ref']=result['snapshot_ref']
                if result.get('comments_observed',0)>0:
                    data['evidence_state']='comments_sampled'
                db.execute('UPDATE research_leads SET data=? WHERE job=? AND ref=?',(dump(data),job['id'],spec['item_ref']))
        if t['kind']=='transcribe' and state=='ok':
            lead=db.execute('SELECT data FROM research_leads WHERE job=? AND ref=?',(job['id'],spec['item_ref'])).fetchone()
            if lead:
                data=json.loads(lead['data'])
                data.update(snapshot_ref=result['snapshot_ref'],evidence_state='audio_sample_transcribed')
                db.execute('UPDATE research_leads SET data=? WHERE job=? AND ref=?',(dump(data),job['id'],spec['item_ref']))
        attempts=t['attempts']+(state not in WAITABLE)
        status='done' if state in ('ok','partial') and not result.get('reason') else 'gap'
        delay=result.get('retry_after_seconds') or 0
        if state in WAITABLE:
            status='pending'
            delay=max(5,delay)
        elif state not in STOPPED and delay and attempts<MAX_FAILURES and result.get('failure_kind')!='local_setup':
            status='pending'
        if result.get('posts_observed') and state!='rate_limited':
            status='done' if not result.get('reason') else 'gap'
        if status=='done' and details.get('evidence_gaps'):
            status='gap'
        db.execute('UPDATE research_tasks SET status=?,due=?,attempts=?,result=?,lease=NULL WHERE id=? AND lease=?',
                   (status,current+delay,attempts,dump(details),t['id'],t['lease']))
        if state in {'paused','login_required'}:
            db.execute("""UPDATE research_tasks SET status='gap',result=?,lease=NULL
                          WHERE job=? AND platform=? AND status='pending' AND id<>?""",
                       (dump(details),job['id'],t['platform'],t['id']))


def _audio_tasks(store,db,job,ref,facet,current):
    for row in _read_entries(store,ref,'attachments',25):
        v=row.get('value') or {}
        if not isinstance(v,dict) or v.get('kind') not in ('audio','video') or not v.get('sha256'):
            continue
        duration=v.get('duration_ms') or 0
        starts=[0] if duration<60000 else sorted({0,(duration//2000),max(0,duration//1000-25)})
        for start in starts:
            _task(db,job,'local-media','transcribe',facet,{'item_ref':ref,'asset_id':row['id'],'start':start,
                  'seconds':25},65,current)
        break


def _seed(store,job,plan):
    for a in plan['angles']:
        sources=plan['index_sources']
        if not sources and plan.get('restrict_index_to_platforms'):
            sources=['mediacrawler-'+p for p in plan['platforms']]+['reddit-'+c for c in plan.get('reddit_communities',[])]
            if 'xhs' in plan['platforms']:
                sources.append('agent-reach-xhs')
            if 'youtube' in plan.get('api_search_sources',[]):
                sources.append('youtube-search')
            if 'reddit' in plan.get('api_search_sources',[]):
                sources.extend(['reddit-search','agent-reach-reddit'])
            # Site-wide search cannot be restricted to a selected community by
            # the index source name, so never add it to a community-only plan.
        # Search each alias separately so an exact alternative cannot suppress the
        # original query's token fallback. Shared references merge in _add.
        for query in a['queries']:
            results=store.search(query,sources,['body','transcript','image_text','visual','comments','platform_fields'],
                                 None,40,None)
            with store.connect(write=True) as db:
                _add(db,job['id'],plan,a['name'],results['items'],query,cache=True)
    with store.connect(write=True) as db:
        db.execute('UPDATE research_jobs SET seeded=1 WHERE id=?',(job['id'],))


def _plan_details(store,cfg,job,plan,current):
    if not plan['max_details']:
        return
    with store.connect(write=True) as db:
        raw=[json.loads(r[0]) for r in db.execute('SELECT data FROM research_leads WHERE job=?',(job['id'],))]
        detail_sources={'mediacrawler-'+p for p in (set(cfg.detail_platforms if cfg else [])&set(plan['platforms']))-{'xhs'}}
        if 'youtube' in plan.get('api_search_sources',[]) and plan['comments']:
            detail_sources.add('youtube-search')
        candidates=[r for r in raw if r['source'] in detail_sources]
        used=db.execute("SELECT count(*) FROM research_tasks WHERE job=? AND kind IN ('detail','youtube_comments','xhs_evidence')",(job['id'],)).fetchone()[0]
        blocked={r[0] for r in db.execute("""SELECT platform FROM research_tasks WHERE job=? AND status='gap'
                  AND json_extract(result,'$.status') IN ('paused','login_required')""",(job['id'],))}
        candidates=[r for r in candidates if ('youtube-api' if r['source']=='youtube-search' else r['source'].removeprefix('mediacrawler-')) not in blocked]
        existing={json.loads(r[0])['item_ref'] for r in db.execute("SELECT spec FROM research_tasks WHERE job=? AND kind IN ('detail','youtube_comments')",(job['id'],))}
        # Start a small evidence batch after initial discovery; save slots for later independent leads.
        pending=db.execute("SELECT count(*) FROM research_tasks WHERE job=? AND kind IN ('discover','reddit','api_search') AND status IN ('pending','running')",(job['id'],)).fetchone()[0]
        granted=max(1,plan['max_details']//2) if pending else plan['max_details']
        discovery_count=db.execute("SELECT count(*) FROM research_tasks WHERE job=? AND kind IN ('discover','reddit','api_search','xhs_evidence')",(job['id'],)).fetchone()[0]
        if (not job['monitor'] and 'xhs' in plan['platforms'] and (plan['comments'] or plan['media'])
                and used<granted and discovery_count<plan['max_discovery'] and 'xhs' not in blocked
                and not db.execute("SELECT 1 FROM research_tasks WHERE job=? AND kind='xhs_evidence'",(job['id'],)).fetchone()):
            xhs=[r for r in raw if r['source']=='mediacrawler-xhs']
            chosen=relevance.shortlist(xhs,1)
            if chosen and chosen[0].get('origins'):
                query=chosen[0]['origins'][0]['query']
                if query:
                    _task(db,job['id'],'xhs','xhs_evidence',chosen[0]['facets'][0],
                          {'item_ref':chosen[0]['item_ref'],'query':query,'comments':plan['comments'],
                           'media':plan['media']},80,current)
                    used+=1
        for lead in relevance.shortlist(candidates,max(granted+used,1)):
            if used>=granted:
                break
            if lead['item_ref'] in existing:
                continue
            if lead['source']=='youtube-search':
                _task(db,job['id'],'youtube-api','youtube_comments',lead['facets'][0],
                      {'item_ref':lead['item_ref'],'comments':plan['comments']},80,current)
                used+=1
                continue
            p=lead['source'].removeprefix('mediacrawler-')
            _task(db,job['id'],p,'detail',lead['facets'][0],{'item_ref':lead['item_ref'],
                  'comments':plan['comments'],'media':plan['media'] and p not in ('tieba','zhihu')},80,current)
            used+=1


def _cycles(store,current,*,api_only=False):
    with store.connect(write=True) as db:
        available=MAX_ACTIVE-db.execute("SELECT count(*) FROM research_jobs WHERE state='queued'").fetchone()[0]
        if available<=0:
            return
        due=db.execute("""SELECT m.* FROM research_monitors m WHERE enabled=1 AND next_at<=?
            AND NOT EXISTS (SELECT 1 FROM research_jobs j WHERE j.monitor=m.id AND j.state='queued')
            ORDER BY next_at, m.id""",(current,)).fetchall()
        for row in due:
            if available<=0:
                break
            db.execute('SAVEPOINT monitor_cycle')
            try:
                options=json.loads(row['plan'])
                special=options.get('special')
                if api_only and (special and special.get('platform')!='youtube-api' or
                                 not special and (options['plan'].get('platforms') or options['plan'].get('reddit_communities'))):
                    continue
                plan=_at_time(options['plan'],current)
                _new(db,plan,plan['platforms'],current,monitor=row['id'],special=special)
                db.execute('UPDATE research_monitors SET next_at=? WHERE id=?',(current+row['interval'],row['id']))
                available-=1
            except sqlite3.Error:
                raise
            except Exception as exc:
                db.execute('ROLLBACK TO monitor_cycle')
                db.execute("UPDATE research_monitors SET next_at=?,last_outcome='schedule_failed' WHERE id=?",
                           (current+row['interval'],row['id']))
                logging.getLogger(__name__).warning("Monitor cycle could not be scheduled (%s)",type(exc).__name__)
            finally:
                db.execute('RELEASE monitor_cycle')


def _elapsed(job,plan,current):
    start=job['started']
    return start is not None and current>=start+plan['max_job_hours']*3600


def _finish(store,job,plan,current):
    with store.connect(write=True) as db:
        if _elapsed(job,plan,current):
            db.execute("UPDATE research_tasks SET status='gap',result=coalesce(result,?),lease=NULL WHERE job=? AND status IN ('pending','running')",
                       (dump({'status':'deadline','reason':'research_window_elapsed'}),job['id']))
        if db.execute("SELECT 1 FROM research_tasks WHERE job=? AND status IN ('pending','running')",(job['id'],)).fetchone():
            return
        gaps=db.execute("SELECT count(*) FROM research_tasks WHERE job=? AND status='gap'",(job['id'],)).fetchone()[0]
        tasks=db.execute('SELECT kind,platform,spec FROM research_tasks WHERE job=?',(job['id'],)).fetchall()
        missing=_unscheduled_sources(plan,tasks)
        state='partial' if gaps or missing else 'finished'
        if not db.execute("UPDATE research_jobs SET state=? WHERE id=? AND state='queued'",(state,job['id'])).rowcount:
            return
        if job['monitor']:
            active=db.execute('SELECT enabled FROM research_monitors WHERE id=?',(job['monitor'],)).fetchone()
            if not active or not active[0]:
                return
            counts=Counter(r['kind'] for r in db.execute('SELECT kind FROM research_monitor_events WHERE monitor=? AND job=?',(job['monitor'],job['id'])))
            gaps=[{'platform':r['platform'],**json.loads(r['result'] or '{}')} for r in db.execute(
                "SELECT platform,result FROM research_tasks WHERE job=? AND status='gap'",(job['id'],))]
            gaps.extend(missing)
            outcome=('sample_incomplete' if gaps else 'changes_observed' if any(k!='baseline' for k in counts)
                     else 'baseline_established' if counts else 'no_changes_in_sample')
            db.execute('''UPDATE research_monitors SET last_outcome=?,
                       last_success_at=CASE WHEN ? THEN ? ELSE last_success_at END,
                       next_at=CASE WHEN next_at<=? THEN ?+interval ELSE next_at END WHERE id=?''',
                       (outcome,int(not gaps),current,current,current,job['monitor']))
            _event(db,job['monitor'],job['id'],'cycle',{'kind':outcome,'counts':dict(counts),'gaps':gaps[:20]})


def step(store,cfg):
    with store.path.with_suffix(store.path.suffix+'.research.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return
        current=time.time()
        _cycles(store,current,api_only=not bool(cfg))
        with store.connect() as db:
            jobs={r['id']:dict(r) for r in db.execute("""SELECT * FROM research_jobs j WHERE state='queued'
                AND (? OR NOT EXISTS (SELECT 1 FROM research_tasks t WHERE t.job=j.id
                     AND t.platform NOT IN ('youtube-api','reddit-api','local-media')))""",(bool(cfg),))}
        for j in jobs.values():
            try:
                plan=json.loads(j['plan'])
                if not j['seeded'] and not j['monitor']:
                    _seed(store,j,plan)
                if _elapsed(j,plan,current):
                    _finish(store,j,plan,current)
            except sqlite3.Error:
                raise
            except Exception as exc:
                _job_error(store,j,exc)
        tasks=_claim(store,current,api_only=not bool(cfg),job_ids=list(jobs))
        def run(t):
            return _cached_execute(store,cfg,t,jobs[t['job']],json.loads(t['spec']))
        if tasks:
            with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
                futures={pool.submit(run,t):t for t in tasks}
                for future in as_completed(futures):
                    t=futures[future]
                    try:
                        _save_result(store,t,jobs[t['job']],future.result())
                    except sqlite3.Error as exc:
                        # Keep the lease for recovery when persistence itself is unavailable.
                        logging.getLogger(__name__).warning("Research task persistence failed (%s)",type(exc).__name__)
                    except Exception as exc:
                        _task_error(store,t,exc)
        for j in jobs.values():
            try:
                plan=json.loads(j['plan'])
                if not _elapsed(j,plan,current):
                    _plan_details(store,cfg,j,plan,current)
                    _finish(store,j,plan,current)
            except sqlite3.Error:
                raise
            except Exception as exc:
                _job_error(store,j,exc)


def _worker_error(exc):
    return dump({'status':'failed','reason':'worker_error','failure_kind':type(exc).__name__})


def _task_error(store,t,exc):
    with store.connect(write=True) as db:
        db.execute("""UPDATE research_tasks SET status='gap',attempts=attempts+1,lease=NULL,result=?
                      WHERE id=? AND lease=? AND status='running'""",(_worker_error(exc),t['id'],t['lease']))


def _job_error(store,job,exc):
    with store.connect(write=True) as db:
        if not db.execute("UPDATE research_jobs SET state='partial' WHERE id=? AND state='queued'",(job['id'],)).rowcount:
            return
        db.execute("""UPDATE research_tasks SET status='gap',lease=NULL,result=?
                      WHERE job=? AND status IN ('pending','running')""",(_worker_error(exc),job['id']))
        if job['monitor']:
            db.execute("UPDATE research_monitors SET last_outcome='sample_incomplete' WHERE id=?",(job['monitor'],))
            _event(db,job['monitor'],job['id'],'cycle',{'kind':'sample_incomplete','gaps':[json.loads(_worker_error(exc))]})


def reddit_sample(store,community):
    from . import reddit_guard
    if not reddit.COMMUNITY.fullmatch(community):
        return {'status':'unsupported','reason':'invalid_community'}
    return reddit_guard.run(store,lambda: reddit.fetch(store,community))


def reddit_status(store):
    from . import reddit_guard
    return reddit_guard.status(store)


def status(store,job,limit=12,*,include_low=False):
    with store.connect() as db:
        row=db.execute('SELECT * FROM research_jobs WHERE id=?',(job,)).fetchone()
        if not row:
            return {'status':'not_found','job_id':job}
        plan=json.loads(row['plan'])
        tasks=[{**{k:t[k] for k in ('platform','kind','facet','status','attempts')},
                'spec':json.loads(t['spec']),'result':json.loads(t['result']) if t['result'] else None,
                'next_at_epoch':t['due'] if t['status']=='pending' else None,
                'lease_recovery_at_epoch':t['due'] if t['status']=='running' else None}
               for t in db.execute('SELECT * FROM research_tasks WHERE job=? ORDER BY id',(job,))]
        leads=[json.loads(r[0]) for r in db.execute('SELECT data FROM research_leads WHERE job=?',(job,))]
        current_refs={r['ref']:r['withdrawn'] for r in db.execute('''SELECT i.ref,i.withdrawn FROM items i
                      JOIN research_leads l ON l.ref=i.ref WHERE l.job=?''',(job,))}
        leads=[r for r in leads if current_refs.get(r['item_ref'])==0]
        dedicated_monitor=any(t['kind'] in ('creator','thread','item_evidence') for t in tasks)
        reviews=[] if dedicated_monitor else [_angle_review(db,a,leads,plan) for a in plan['angles']]
    filtered=relevance.shortlist(leads,limit,include_low=include_low)
    eligible=filtered if not include_low else relevance.shortlist(leads,limit)
    coverage=[]
    for angle in plan['angles']:
        name=angle['name']
        matched=[r for r in eligible if name in r['facets']]
        credible=sum(r['quality']['label']=='promising' or r['evidence_state']!='lead' for r in matched)
        coverage.append({'angle':name,'candidates':sum(name in r['facets'] for r in leads),'selected':len(matched),
                         'promising_or_deep_read':credible,
                         'state':'sample_has_leads' if credible else 'needs_verification' if matched else 'insufficient_evidence'})
    next_at=min((t['next_at_epoch'] for t in tasks if t['status']=='pending'),default=None)
    lease_expiry=min((t['lease_recovery_at_epoch'] for t in tasks if t['status']=='running'),default=None)
    for item in filtered:
        angles=[a for a in plan['angles'] if a['name'] in item.get('facets',[])]
        anchors=[q for a in angles for q in a['queries']]
        facet=angles[0]['name'] if angles else ''
        item['quality']=relevance.objective(item,anchors,facet,item['quality'])
        item['content_kind']=item['quality']['content_kind']
        item['kind_reason']=item['quality']['kind_reason']
    missing=_unscheduled_sources(plan,[{'kind':t['kind'],'platform':t['platform'],'spec':dump(t['spec'])} for t in tasks])
    used=sum(t['kind'] in ('discover','reddit','api_search','xhs_evidence') for t in tasks)
    budget={'planned_calls':used,'limit':plan['max_discovery'],'unallocated':max(0,plan['max_discovery']-used)}
    for review in reviews:
        followups=[t for t in tasks if t['facet']==review['angle'] and t['spec'].get('adaptive')=='evidence_gap']
        review['followups']=[{'query':t['spec']['query'],'platform':t['platform'],'status':t['status']} for t in followups]
        if not review['citations'] and followups and followups[-1]['status'] in ('pending','running'):
            review['action']='await_scheduled_followup'
        elif review['citations'] and len(review['index_sources'])==1:
            review['action']='verify_quote_and_seek_independent_source'
    return {'status':row['state'],'job_id':job,'question':plan['question'],'scope':'observed_samples_only',
            **({'item_ref':plan['item_evidence']['item_ref']} if 'item_evidence' in plan else {}),
            'index_only':plan.get('index_only',not tasks),
            'next_at_epoch':next_at,'lease_recovery_at_epoch':lease_expiry,'has_pending_work':next_at is not None or lease_expiry is not None,
            'started_at_epoch':row['started'],
            'quality_counts':dict(Counter(r['quality']['label'] for r in leads)),
            'candidate_count':len(leads),'selected':filtered,'include_low':include_low,'coverage':coverage,'tasks':tasks,'unscheduled_sources':missing,
            'evidence_review':reviews,'discovery_budget':budget,'index_scope':'previously_ingested_records','no_full_site_claim':True}


def cancel(store,job):
    with store.connect(write=True) as db:
        db.execute("UPDATE research_jobs SET state='cancelled' WHERE id=? AND state='queued'",(job,))
        db.execute("UPDATE research_tasks SET status='cancelled',lease=NULL WHERE job=? AND status IN ('pending','running')",(job,))
    return status(store,job,1)


def monitors(store):
    with store.connect() as db:
        return [{**{k:r[k] for k in ('id','interval','next_at','enabled','last_attempt_at','last_run_at','last_success_at',
                                      'last_outcome','active_job_id')},**json.loads(r['plan'])}
                for r in db.execute('''SELECT m.*, (SELECT id FROM research_jobs j WHERE j.monitor=m.id AND j.state='queued'
                                       LIMIT 1) AS active_job_id FROM research_monitors m ORDER BY created DESC LIMIT 50''')]


def set_monitor(store,ident,enabled):
    with store.connect(write=True) as db:
        changed=db.execute('UPDATE research_monitors SET enabled=? WHERE id=?',(int(enabled),ident)).rowcount
        if changed and not enabled:
            db.execute("UPDATE research_jobs SET state='cancelled' WHERE monitor=? AND state='queued'",(ident,))
            db.execute("UPDATE research_tasks SET status='cancelled',lease=NULL WHERE job IN (SELECT id FROM research_jobs WHERE monitor=? AND state='cancelled') AND status IN ('pending','running')",(ident,))
    return {'status':('enabled' if enabled else 'paused') if changed else 'not_found','monitor_id':ident}


def delete_monitor(store,ident):
    with store.connect(write=True) as db:
        if not db.execute('SELECT 1 FROM research_monitors WHERE id=?',(ident,)).fetchone():
            return {'status':'not_found','monitor_id':ident}
        db.execute("UPDATE research_jobs SET state='cancelled' WHERE monitor=? AND state='queued'",(ident,))
        db.execute("UPDATE research_tasks SET status='cancelled',lease=NULL WHERE job IN (SELECT id FROM research_jobs WHERE monitor=? AND state='cancelled') AND status IN ('pending','running')",(ident,))
        db.execute('DELETE FROM research_monitor_events WHERE monitor=?',(ident,))
        db.execute('DELETE FROM research_monitor_seen WHERE monitor=?',(ident,))
        db.execute('DELETE FROM research_monitor_lanes WHERE monitor=?',(ident,))
        db.execute('UPDATE research_jobs SET monitor=NULL WHERE monitor=?',(ident,))
        db.execute('DELETE FROM research_monitors WHERE id=?',(ident,))
    return {'status':'deleted','monitor_id':ident,'indexed_evidence':'retained'}


def monitor_updates(store,ident,cursor,limit):
    from .maintenance import event_floor
    with store.connect() as db:
        if not db.execute('SELECT 1 FROM research_monitors WHERE id=?',(ident,)).fetchone():
            return {'status':'not_found'}
        try:
            secs=store.decode(cursor,'research-monitor:'+ident)[0] if cursor else 0
        except ValueError:
            return {'status':'invalid_cursor'}
        floor=event_floor(db,'monitor',ident)
        rows=db.execute('SELECT * FROM research_monitor_events WHERE monitor=? AND seq>? ORDER BY seq LIMIT ?',
                        (ident,secs,limit+1)).fetchall()
    page=rows[:limit]
    return {'status':'ok','events':[{'job_id':r['job'],'event':r['kind'],**json.loads(r['payload'])} for r in page],
            'has_more':len(rows)>limit,'history_truncated':secs<floor,
            'next_cursor':store.cursor('research-monitor:'+ident,page[-1]['seq'] if page else max(secs,floor))}
