"""Import Agent-Reach v1 envelopes without running it or accessing accounts."""
import hashlib
import json
import re
from urllib.parse import urlsplit, urlunsplit

from .models import Batch
from .store import dump

CHANNELS = {'xiaohongshu': 'agent-reach-xhs', 'reddit': 'agent-reach-reddit'}


def _post(channel, url):
    try:
        p=urlsplit(url or '')
        if p.scheme!='https' or p.username is not None or p.port not in (None,443):
            raise ValueError
        if channel=='xiaohongshu' and p.hostname in ('xiaohongshu.com','www.xiaohongshu.com'):
            match=re.fullmatch(r'/(?:explore|search_result|note)/([0-9a-fA-F]{24})/?',p.path)
            if match:
                ident=match[1].lower()
                return ident, 'https://www.xiaohongshu.com/explore/'+ident
        if channel=='reddit' and p.hostname in ('reddit.com','www.reddit.com','old.reddit.com'):
            match=re.fullmatch(r'/r/([A-Za-z0-9_]{2,21})/comments/([a-z0-9]+)/?(?:[^/]*/?)?',p.path)
            if match:
                return match[2], f'https://www.reddit.com/r/{match[1]}/comments/{match[2]}/'
    except (ValueError,TypeError):
        pass
    raise ValueError('expected a direct platform post URL')


def _ref(source, ident):
    return hashlib.sha256(dump([source,ident]).encode()).hexdigest()


def _comment(row):
    text=row.get('text')
    if not isinstance(text,str) or not text.strip() or re.fullmatch(r'\s*\[\+\d+ more .+\]\s*',text):
        return None
    raw=row.get('raw') if isinstance(row.get('raw'),dict) else row
    author=row.get('author') or raw.get('author')
    user=raw.get('userId') or raw.get('user_id')
    # These backends expose no comment ID: this is an observation fingerprint,
    # not a platform identity and must never drive comment-change monitoring.
    identity=json.dumps([author,text,raw.get('time'),raw.get('is_reply'),raw.get('reply_to')],ensure_ascii=False)
    result={'id':'observation-'+hashlib.sha256(identity.encode()).hexdigest(),
            'text':text[:32000], 'origin':'source',
            'value':{'identity':'content_fingerprint_not_comment_id','is_reply':raw.get('is_reply'),
                     'reply_to':str(raw.get('reply_to') or '')[:200], 'display_time':str(raw.get('time') or '')[:200]}}
    if isinstance(author,str) and author not in ('','[deleted]'):
        result['author']=author[:200]
    if isinstance(user,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,200}',user):
        result['author_id']=user
    return result


def _media(raw):
    if not isinstance(raw,dict):
        return []
    values=[]
    for key,kind in (('preview_image_url','image'),('gallery_urls','image'),('images','image')):
        for url in raw.get(key) if isinstance(raw.get(key),list) else [raw.get(key)]:
            if not isinstance(url,str):
                continue
            try:
                p=urlsplit(url)
                if p.scheme not in ('http','https') or not p.hostname or p.username is not None:
                    continue
                clean=urlunsplit((p.scheme,p.netloc,p.path,'',''))
                if len(clean)>2048 or (kind,clean) in values:
                    continue
                values.append((kind,clean))
            except ValueError:
                continue
    return [{'id':'ref-'+hashlib.sha256((kind+'\0'+url).encode()).hexdigest(),
             'text':kind,'origin':'source','value':{'kind':kind,'reference':url,'read':False,'source_field':'agent_reach'}}
            for kind,url in values[:100]]


def import_result(store, envelope, target=None):
    if not isinstance(envelope,dict) or envelope.get('schema_version')!=1 or envelope.get('ok') is not True:
        raise ValueError('expected a successful Agent-Reach schema v1 envelope')
    if len(json.dumps(envelope,ensure_ascii=False).encode('utf-8'))>4*1024*1024:
        raise ValueError('Agent-Reach result exceeds size limit')
    channel=envelope.get('channel'); action=envelope.get('action'); source=CHANNELS.get(channel)
    allowed={'xiaohongshu':{'search','read','comments'},'reddit':{'search','read','subreddit'}}
    if not source or action not in allowed[channel] or not isinstance(envelope.get('items'),list):
        raise ValueError('unsupported Agent-Reach channel or action')
    if len(envelope['items'])>1000 or any(not isinstance(row,dict) for row in envelope['items']):
        raise ValueError('invalid Agent-Reach items')
    if action in ('read','comments'):
        ident,url=_post(channel,target)
        if action=='read' and len(envelope['items'])!=1:
            raise ValueError('read result must contain exactly one post')
        for row in envelope['items']:
            if row.get('url') and _post(channel,row['url'])[0]!=ident:
                raise ValueError('result URL does not match target')
        previous=store.item(_ref(source,ident),None)
        if action=='comments' and previous['status']!='ok':
            raise ValueError('import the post search or read result before its comments')
    else:
        ident=url=previous=None
    items=[]
    if action=='comments':
        rows=[v for row in envelope['items'] if (v:=_comment(row))]
        rows=list({v['id']:v for v in rows}.values())
        item={'id':ident,'url':url,'title':previous['title'],
              'sections':{'comments':rows},'coverage':{'comments':{'state':'sampled',
              'reason':'loaded comments only; IDs are content fingerprints, not stable platform IDs; reply links not verified'}}}
        for key in ('author_id','author_name','published_at'):
            if previous.get(key): item[key]=previous[key]
        items=[item]
    else:
        for row in envelope['items']:
            raw=row.get('raw') if isinstance(row.get('raw'),dict) else {}
            post_raw=raw.get('post') if isinstance(raw.get('post'),dict) else raw
            try:
                post_id,post_url=(ident,url) if action=='read' else _post(channel,row.get('url'))
            except ValueError:
                continue
            title=row.get('title') if isinstance(row.get('title'),str) else ''
            text=(post_raw.get('text') if channel=='reddit' and action=='read' else row.get('text'))
            text=text if isinstance(text,str) else ''
            if not title and action=='read' and previous and previous['status']=='ok': title=previous['title']
            item={'id':post_id,'url':post_url,'title':title[:1000]}
            author=row.get('author') or post_raw.get('author')
            if isinstance(author,str) and author not in ('','[deleted]'): item['author_name']=author[:200]
            if isinstance(row.get('published_at'),str): item['published_at']=row['published_at'][:80]
            sections={}; coverage={}
            if text:
                sections['body']=[{'id':f'body-{i//32000}','text':text[i:i+32000],'origin':'source'} for i in range(0,min(len(text),32000*100),32000)]
                coverage['body']={'state':'sampled','reason':'Agent-Reach returned text; source completeness not established'}
            assets=_media(post_raw)
            if assets:
                sections['attachments']=assets
                coverage['attachments']={'state':'sampled','reason':'returned media references; URL query removed; files not fetched'}
            if channel=='reddit' and action=='read' and isinstance(raw.get('comments'),list):
                comments=[v for x in raw['comments'] if isinstance(x,dict) and x.get('type')!='NOTICE' and (v:=_comment(x))]
                sections['comments']=list({x['id']:x for x in comments}.values())
                coverage['comments']={'state':'sampled','reason':'loaded comments only; IDs are content fingerprints, not stable platform IDs; reply links not verified'}
            item.update(sections=sections,coverage=coverage)
            items.append(item)
    if envelope['items'] and not items:
        raise ValueError('no recognized direct post URLs in Agent-Reach result')
    batch=Batch.model_validate({'source':source,'items':list({item['id']:item for item in items}.values())})
    result=store.ingest(batch,candidate_limit=100,metadata_only=action in ('search','subreddit'))
    return {**result,'scope':'imported_agent_reach_sample','action':action,'backend':envelope.get('backend'),
            'live_fetch_performed':False,'not_covered':['platform_completeness','stable_comment_ids','media_files'],
            'input_rows':len(envelope['items']),'posts_observed':len(batch.items),
            'skipped_or_duplicate_rows':len(envelope['items'])-len(batch.items) if action in ('search','subreddit') else None}
