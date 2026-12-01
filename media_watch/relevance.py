"""Transparent lead ranking. Scores guide sampling; they do not establish facts."""
from collections import Counter
from datetime import datetime, timezone
import re
from urllib.parse import urlsplit

from .store import fold

COMMERCIAL={
    'transaction':r'限时优惠|全网最低|团购链接|下单|到手价|领券|优惠码|抢购|coupon code|use my code|buy now',
    'contact':r'私信领取|加微|加v|加vx|主页链接|进群|商务合作|dm (me|us)|link in bio',
    'disclosure':r'#\s*(?:ad\b|广告|推广|赞助)|付费推广|广告合作|品牌合作|含佣金|affiliate link|sponsored by',
    'hype':r'闭眼入|必买|错过再等|冲就完了|保证收益|保赚|稳赚|guaranteed returns',
}
FIRSTHAND={
    'firsthand':r'亲测|实测|自费|住了|住过|买了|去了|试过|回访|用了|踩坑|亲身|对比测试|(?:i|we) (?:bought|tried|tested|visited|lived)',
    'record':r'合同|收据|账单|原始数据|发票|截图|公告|财报|原文|监管披露|工单|测试报告|receipt|filing|study|source document',
    'counterpoint':r'缺点|不推荐|不建议|没达到|失败|退货|退租|避坑|复盘|更正|实际不|反例|failed|correction|drawbacks',
}
STOP={'the','and','for','are','with','what','how','best','about','from','建议','怎样','什么','怎么样','推荐','最近'}
CONTENT_RULES=(
    ('marketing',r'领取|全套|包就业|训练营|副业|变现|引流|私信|加微|限时优惠|下单'),
    ('tutorial',r'教程|入门|实战课|手把手|零基础|快速构建'),
    ('incident',r'入侵|泄露|失控|漏洞披露|通报|安全弱点|安全漏洞|事件'),
    ('analysis',r'解析|复盘|原理|威胁建模'),
    ('question',r'\?|？'),
    ('news',r'发布|公告|报道'),
)


def classify(title,body=''):
    text=fold((title or '')+' '+(body or ''))
    for kind,pattern in CONTENT_RULES:
        if found:=re.search(pattern,text):
            return kind,'matched:'+found.group()
    return 'unknown','no_matching_rule'


def objective(candidate,anchors,facet,quality):
    title=fold(candidate.get('title') or '')
    body=fold(candidate.get('body_preview') or '')
    needles=sorted(set().union(*(terms(a) for a in anchors)),key=lambda x:(-len(x),x))
    title_hits=[title.find(t) for t in needles if t in title]
    positions=[body.find(t) for t in needles if t in body]
    focus=terms(facet or '')
    focus_seen=terms(title+' '+body)
    coverage=round(len(focus&focus_seen)/len(focus),3) if focus else None
    signals=[]
    if title_hits: signals.append('title_hit')
    if positions: signals.append('body_hit')
    if coverage: signals.append('facet_match')
    if not signals: signals.append('no_observed_query_match')
    kind,reason=classify(title,body)
    return {'title_hit':bool(title_hits),'title_hit_position':min(title_hits) if title_hits else None,
            'body_hit_count':sum(body.count(t) for t in needles),
            'body_first_hit_ratio':round(min(positions)/len(body),3) if positions and body else None,
            'facet_coverage':coverage,'time_scope':quality.get('time_scope','unknown'),
            'engagement':None,'author_history':None,'content_kind':kind,'kind_reason':reason,
            'signals':signals,'label':quality.get('label'),
            'ranking_hint':quality.get('score'),'not_evidence':True}


def terms(text):
    text=fold(text)
    result=[]
    for run in re.findall(r'[\u3400-\u9fff]+|[a-z0-9]+',text):
        if not run.isascii():
            result.extend(run[i:i+2] for i in range(len(run)-1))
            if len(run)==1:
                result.append(run)
        elif len(run)>1 and run not in STOP:
            result.append(run)
    return set(result)-STOP


def timestamp(value):
    try:
        item=datetime.fromisoformat((value or '').replace('Z','+00:00'))
        return (item if item.tzinfo else item.replace(tzinfo=timezone.utc)).timestamp()
    except (AttributeError,ValueError,OverflowError,OSError):
        return None


def normalized(text):
    return re.sub(r'[^\w\u3400-\u9fff]','',fold(text))


def assess(candidate, anchors, facet, *, after=None, before=None):
    title=fold(candidate.get('title') or '')
    body=fold(candidate.get('body_preview') or '')
    whole=f'{title} {body}'
    seen=terms(whole)
    groups=[terms(seed) for seed in anchors]
    score=max((len(group&seen)/len(group) for group in groups if group),default=0)
    focus=terms(facet or '')
    focused=len(focus&seen)/len(focus) if focus else 0
    signals=[k for k,v in COMMERCIAL.items() if re.search(v,whole)]
    evidence=[k for k,v in FIRSTHAND.items() if re.search(v,whole)]
    # A complaint quoting a code is not automatically an ad. Preserve mixed leads.
    weight=sum(2 if k in ('transaction','contact','disclosure') else 1 for k in signals)
    label=('off_topic' if score<.32 else 'promo_likely' if weight>=4 and 'firsthand' not in evidence else
           'mixed_commercial' if weight>=2 else 'promising' if score>=.50 and evidence else 'unverified')
    stamp=timestamp(candidate.get('published_at'))
    time_scope='unknown' if stamp is None else ('outside' if (after is not None and stamp<after) or
                                                  (before is not None and stamp>before) else 'inside')
    return {'label':label,'relevance':round(score,3),'facet_match':round(focused,3),'time_scope':time_scope,
            'signals':signals+evidence,'score':round(score*5+focused*2+len(evidence)*.8-weight*.65,3)}


def similarity_keys(candidate):
    try:
        url=urlsplit(candidate.get('url') or '')
        host=(url.hostname or '').lower()
        path=url.path.rstrip('/')
        # Known post identities are independent of navigation tokens, slugs and
        # search/detail URL variants. Other sites retain the query string.
        xhs=re.fullmatch(r'/(?:explore|search_result|note)/([0-9a-fA-F]{24})',path)
        reddit=re.fullmatch(r'/r/[A-Za-z0-9_]+/comments/([a-z0-9]+)(?:/[^/]*)?',path)
        if host in ('xiaohongshu.com','www.xiaohongshu.com') and xhs:
            url_key=('xiaohongshu-post',xhs[1].lower())
        elif host in ('reddit.com','www.reddit.com','old.reddit.com') and reddit:
            url_key=('reddit-post',reddit[1])
        else:
            url_key=(url.hostname,path,url.query) if url.hostname and url.path.strip('/') else ''
    except ValueError:
        url_key=''
    body=normalized(candidate.get('body_preview') or '')
    return [str(url_key) if url_key else '', body if len(body)>=28 else '']


def shortlist(rows, limit=20, *, include_low=False):
    """Keep separate accounts and facets in view without counting duplicate copies."""
    chosen=[]
    sources,authors,facets=Counter(),Counter(),Counter()
    groups={}
    order=sorted(rows,key=lambda r:(-r['quality']['score'],r['item_ref']))
    while order and len(chosen)<limit:
        def priority(row):
            owner=(row['source'],row.get('author_id') or row['item_ref'])
            kind,_=classify(row.get('title'),row.get('body_preview'))
            adjustment={'marketing':-4,'tutorial':-1,'incident':1,'analysis':1}.get(kind,0)
            return (row['quality']['score']+adjustment-sources[row['source']]*.45-authors[owner]*1.6-
                    min((facets[f] for f in row['facets']),default=0)*.45)
        row=max(order,key=priority)
        order.remove(row)
        quality=row['quality']
        if not include_low and (quality['label'] in ('promo_likely','off_topic') or quality['time_scope']=='outside'):
            continue
        keys=[(i,k) for i,k in enumerate(similarity_keys(row)) if k]
        matches=[groups[k] for k in keys if k in groups]
        if matches:
            matches[0]['possible_copies'].append({'item_ref':row['item_ref'],'source':row['source'],'url':row['url'],
                                                  'title':row.get('title'),'published_at':row.get('published_at'),
                                                  'similarity':1.0,'basis':'exact_url_or_normalized_text'})
            continue
        row={**row,'possible_copies':[]}
        for key in keys:
            groups[key]=row
        chosen.append(row)
        sources[row['source']]+=1
        authors[(row['source'],row.get('author_id') or row['item_ref'])]+=1
        facets.update(row['facets'])
    headings={}
    for row in chosen:
        title=normalized(row.get('title') or '')
        if len(title)>=20:
            headings.setdefault(title,[]).append(row)
    for siblings in headings.values():
        if len(siblings)>1:
            for row in siblings:
                row['shared_title_with']=[peer['item_ref'] for peer in siblings if peer is not row][:5]
    return chosen


def fallback(query, facet, used, *, promo=False):
    signals={'experience':('自费 实测','缺点','回访'), 'records':('公告 原文','报告','实际数据'),
             'risks':('踩坑','更正','不推荐'), 'discussion':('实测','经验','优缺点')}
    additions=signals.get(facet,signals['discussion'])
    if query.isascii():
        additions=('firsthand experience','drawbacks','source report') if promo else ('experience','discussion','update')
    for suffix in additions:
        phrase=f'{query} {suffix}'
        if len(phrase)<=160 and phrase not in used:
            return phrase
    return None
