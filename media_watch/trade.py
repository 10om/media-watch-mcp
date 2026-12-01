"""Conservative, on-demand transaction clues from retained evidence, not market facts."""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import json
import re
from statistics import median

from .store import fold

SENTENCE = re.compile(r"[^。！？!?；;\n]+")
AMOUNT = re.compile(r"(?<![\d.,])(?P<prefix>¥|￥|\$|人民币\s*)?\s*(?P<low>\d+(?:\.\d+)?)(?:\s*[-~～至到]\s*(?P<high>\d+(?:\.\d+)?))?\s*(?P<unit>元|块钱|块|人民币|美元|美金|RMB|CNY|USD)(?![a-zA-Z0-9])", re.I)
EXCLUDE = re.compile(r"播放|点赞|粉丝|阅读量|浏览量|优惠|折扣|预算|成本|工资|薪资|年薪|月薪|原价|曾经|以前|去年|上月|最高|赚(?:了|到)?")
TYPES = (
    ("platform_rule", "platform", re.compile(r"抽成|佣金|手续费|平台.{0,8}(?:规则|收费)")),
    ("claimed_transaction", "unknown", re.compile(r"成交(?:价|了|为)?|卖出(?:价|了|为)?")),
    ("asking_quote", "buyer", re.compile(r"求报价|求价|多少钱|怎么收费|多少(?:元|块)|求代做")),
    ("offer", "seller", re.compile(r"报价|售价|收费|价格|定价|标价|出售|卖价|起售")),
)


def _date(value):
    if not value:
        return None
    try:
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return value.astimezone(timezone.utc) if value.tzinfo else None
    except (ValueError, TypeError, AttributeError):
        return None


def extract(text):
    """One candidate per unambiguous sentence; rules deliberately allow false negatives."""
    found=[]
    for sentence_match in SENTENCE.finditer(text):
        sentence=sentence_match.group().strip()
        if not sentence or EXCLUDE.search(sentence):
            continue
        kind=next(((name,role) for name,role,pattern in TYPES if pattern.search(sentence)),None)
        if not kind:
            continue
        amounts=list(AMOUNT.finditer(sentence))
        if len(amounts)>1:
            continue
        if not amounts and kind[0] not in ('asking_quote','platform_rule'):
            continue
        amount=amounts[0] if amounts else None
        if amount and amount.group('prefix')=='$' and amount.group('unit').upper() not in ('美元','美金','USD'):
            continue
        unit=amount.group('unit').upper() if amount else None
        currency=('USD' if unit in ('美元','美金','USD') else 'CNY') if amount else None
        found.append({'signal_type':kind[0], 'role':kind[1],
                      'amount_text':amount.group().strip() if amount else None,
                      'currency':currency, 'context':sentence[:500],
                      'classification':'rule_candidate_requires_review'})
    return found


def query(store, topic, *, sources=(), alternatives=(), after=None, before=None, max_items=200):
    """Scan a bounded set of matching index snapshots, never collect from a platform."""
    if after and before and after>=before:
        raise ValueError('published_after must precede published_before')
    cursor=None
    items=[]
    search_status=None
    coverage=[]
    while len(items)<max_items:
        page=store.search(topic, sorted(set(sources)), ['title','body','comments','transcript'], None,
                          min(20,max_items-len(items)), cursor, alternatives=alternatives)
        items.extend(page['items'])
        search_status=page['status']
        coverage=page['coverage']
        cursor=page['next_cursor']
        if not cursor:
            break
    samples=[]
    unknown_dates=0
    evidence_truncated=0
    seen=set()
    with store.connect() as db:
        for item in items:
            rows=db.execute("SELECT section,data FROM evidence WHERE seq=? AND section IN ('body','comments','transcript') ORDER BY section,pos LIMIT 501", (item['snapshot_ref'],)).fetchall()
            evidence_truncated+=len(rows)>500
            for row in rows[:500]:
                evidence=json.loads(row['data'])
                for candidate in extract(evidence['text']):
                    # Comment dates belong to the comment, not its parent post.
                    stamp=evidence.get('published_at') if row['section']=='comments' else item.get('published_at')
                    date=_date(stamp)
                    if (after or before) and date is None:
                        unknown_dates+=1
                        continue
                    if date and ((after and date<after) or (before and date>=before)):
                        continue
                    key=(item['item_ref'], row['section'], evidence['id'], fold(candidate['context']))
                    if key in seen:
                        continue
                    seen.add(key)
                    author=evidence.get('author_id') if row['section']=='comments' else item.get('author_id')
                    samples.append({**candidate,'item_ref':item['item_ref'], 'snapshot_ref':item['snapshot_ref'],
                        'source':item['source'], 'url':evidence.get('url') or item['url'],
                        'evidence_section':row['section'], 'evidence_id':evidence['id'],
                        'origin':evidence['origin'], 'published_at':stamp, 'observed_at':item['observed_at'],
                        'author_id':author, 'start_ms':evidence.get('start_ms'), 'end_ms':evidence.get('end_ms')})
    authors={(s['source'],s['author_id']) for s in samples if s['author_id']}
    return {'status':'partial', 'scope':'bounded_local_index', 'search_status':search_status,
            'items_scanned':len(items), 'scan_limit':max_items, 'scan_truncated':bool(cursor),
            'items_with_evidence_truncated':evidence_truncated,
            'date_basis':'comment publication time for comments; post publication time for body and transcript',
            'undated_candidates_excluded':unknown_dates, 'candidate_count':len(samples),
            'known_source_local_authors':len(authors), 'unknown_author_candidates':sum(not s['author_id'] for s in samples),
            'signal_counts':dict(Counter(s['signal_type'] for s in samples)), 'samples':samples[:200],
            'samples_truncated':len(samples)>200,
            'coverage':coverage, 'limitations':['rule-based candidates require review; extraction may miss signals',
                'matching posts are a bounded index sample, not a complete market',
                'topic matches the post; individual comments may discuss a different subject',
                'reposts and the same person across platforms can inflate source-local author counts',
                'offers and claimed transactions do not prove payment',
                'currency amounts are not aggregated across potentially different offerings']}


def compare_windows(store, topic, *, start, end, sources=(), alternatives=(), max_items=200):
    """Compare equal consecutive publication windows; offer amounts remain unverified samples."""
    if not start or not end or start>=end:
        raise ValueError('provide a valid current window with start before end')
    previous_start=start-(end-start)
    previous=query(store,topic,sources=sources,alternatives=alternatives,after=previous_start,before=start,max_items=max_items)
    current=query(store,topic,sources=sources,alternatives=alternatives,after=start,before=end,max_items=max_items)

    def summarize(result):
        # Do not compute distributions from the 200-row output prefix if it is
        # truncated, or imply comparability across currencies or service units.
        truncated=result['scan_truncated'] or result['samples_truncated'] or bool(result['items_with_evidence_truncated'])
        amounts={}
        for sample in result['samples']:
            if sample['signal_type']!='offer' or not sample['amount_text']:
                continue
            match=AMOUNT.fullmatch(sample['amount_text'])
            if not match:
                continue
            low=Decimal(match['low']); high=Decimal(match['high'] or match['low'])
            if high<low:
                continue
            amounts.setdefault(sample['currency'],[]).append((low,high))
        ranges={}
        if not truncated:
            for currency, values in amounts.items():
                single=[low for low,high in values if low==high]
                ranges[currency]={'offers_with_amount':len(values),'minimum':str(min(x[0] for x in values)),
                                  'maximum':str(max(x[1] for x in values)),
                                  'single_amount_count':len(single),
                                  'single_amount_median':str(median(single)) if len(single)>=3 else None}
        return {'candidate_count':result['candidate_count'],'known_source_local_authors':result['known_source_local_authors'],
                'unknown_author_candidates':result['unknown_author_candidates'],
                'signal_counts':result['signal_counts'],'offer_amounts_by_currency':ranges,
                'distribution_unavailable_reason':'scan_or_evidence_truncated' if truncated else None,
                'undated_candidates_excluded':result['undated_candidates_excluded'],
                'items_scanned':result['items_scanned'],'scan_truncated':result['scan_truncated'],
                'samples_truncated':result['samples_truncated'],
                'items_with_evidence_truncated':result['items_with_evidence_truncated'],
                'samples':result['samples'],'coverage':result['coverage']}
    first,second=summarize(previous),summarize(current)
    return {'status':'partial','scope':'bounded_local_index',
            'previous':{'start':previous_start.isoformat(),'end':start.isoformat(),**first},
            'current':{'start':start.isoformat(),'end':end.isoformat(),**second},
            'candidate_count_difference':second['candidate_count']-first['candidate_count'],
            'limitations':['publication-time samples; missing dates excluded',
                'rule-based signals are unverified and may be wrong or omitted',
                'offers may describe different goods, units or duration; ranges are not a market price',
                'counts reflect the indexed sample, not all transactions or independent people',
                'a difference between samples does not establish a market trend']}
