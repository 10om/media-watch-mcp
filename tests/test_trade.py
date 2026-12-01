from datetime import datetime, timezone
import asyncio
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from media_watch.models import Batch
from media_watch.store import Store
from media_watch.trade import extract, query, compare_windows


class TradeSignals(unittest.TestCase):
    def test_adjacent_windows_disclose_samples_and_incomplete_scans(self):
        with TemporaryDirectory() as root:
            store=Store(Path(root)/'db.sqlite')
            rows=[]
            for i,(date,price) in enumerate([('2026-01-15',100),('2026-02-10',300),('2026-02-11',500),('2026-02-12',700)]):
                rows.append({'id':str(i),'title':'设计服务','url':f'https://example.org/{i}','author_id':f'seller-{i}',
                    'published_at':date+'T00:00:00Z','sections':{'body':[{'id':'b','origin':'source','text':f'设计服务报价{price}元'}]},
                    'coverage':{'body':{'state':'sampled'}}})
            store.ingest(Batch.model_validate({'source':'demo','items':rows}))
            start=datetime(2026,2,1,tzinfo=timezone.utc); end=datetime(2026,3,1,tzinfo=timezone.utc)
            result=compare_windows(store,'设计服务',start=start,end=end)
            current=result['current']
            self.assertEqual(current['candidate_count'],3)
            self.assertEqual(current['offer_amounts_by_currency']['CNY']['single_amount_median'],'500')
            self.assertEqual(result['previous']['candidate_count'],1)
            self.assertEqual(result['candidate_count_difference'],2)
            self.assertEqual(len(current['samples']),3)
            bounded=compare_windows(store,'设计服务',start=start,end=end,max_items=1)
            self.assertTrue(bounded['current']['scan_truncated'])
            self.assertEqual(bounded['current']['offer_amounts_by_currency'],{})
            self.assertEqual(bounded['current']['distribution_unavailable_reason'],'scan_or_evidence_truncated')
    def test_conservative_extraction(self):
        self.assertEqual(extract('服务报价300-800元，每次交付。')[0]['amount_text'], '300-800元')
        self.assertEqual(extract('求代做，多少钱？')[0]['signal_type'], 'asking_quote')
        self.assertEqual(extract('报价300元，播放量100万。'), [])
        self.assertEqual(extract('售价300元或500元'), [])
        self.assertEqual(extract('播放量72828'), [])
        self.assertEqual(extract('年薪报价300元'), [])

    def test_window_uses_comment_time_and_retained_evidence(self):
        with TemporaryDirectory() as root:
            store=Store(Path(root)/'db.sqlite')
            store.ingest(Batch.model_validate({'source':'demo','items':[
                {'id':'one','title':'设计服务','url':'https://example.com/1', 'author_id':'seller',
                 'published_at':'2026-01-01T00:00:00+00:00',
                 'sections':{'body':[{'id':'b','origin':'source','text':'设计服务报价300元'}],
                   'comments':[{'id':'c','origin':'source','text':'求代做多少钱','author_id':'buyer','published_at':'2026-02-02T00:00:00+00:00'},
                               {'id':'d','origin':'source','text':'求报价多少钱'}]},
                 'coverage':{'body':{'state':'sampled'},'comments':{'state':'sampled'}}}]}))
            result=query(store,'设计服务',after=datetime(2026,2,1,tzinfo=timezone.utc),before=datetime(2026,3,1,tzinfo=timezone.utc))
            self.assertEqual(result['candidate_count'],1)
            self.assertEqual(result['undated_candidates_excluded'],1)
            self.assertEqual(result['known_source_local_authors'],1)
            sample=result['samples'][0]
            self.assertEqual((sample['evidence_section'],sample['evidence_id']),('comments','c'))
            self.assertEqual(store.page(sample['item_ref'],'comments',sample['snapshot_ref'],5,None,'c')['status'],'ok')
            self.assertEqual(result['status'],'partial')

    def test_stdio_tool_date_bounds_and_citation(self):
        with TemporaryDirectory() as root:
            db=Path(root)/'db.sqlite'
            store=Store(db)
            store.ingest(Batch.model_validate({'source':'demo','items':[
                {'id':'one','title':'设计服务','url':'https://example.com/1',
                 'published_at':'2026-02-02T00:00:00+00:00',
                 'sections':{'body':[{'id':'b','origin':'source','text':'设计服务报价300元'}]},
                 'coverage':{'body':{'state':'sampled'}}}]}))
            async def check():
                params=StdioServerParameters(command=sys.executable,cwd=str(Path(__file__).resolve().parents[1]),
                    args=['-E','-m','media_watch','--db',str(db),'serve'],
                    env={**os.environ,
                         'MEDIA_WATCH_REDDIT_ACCESS_TOKEN':'','MEDIA_WATCH_REDDIT_USER_AGENT':'',
                         'AMAP_MAPS_API_KEY':''})
                async with stdio_client(params) as (reader,writer),ClientSession(reader,writer) as client:
                    await client.initialize()
                    amap=await client.call_tool('search_amap_places',{'keywords':'咖啡','city_limit':True})
                    self.assertFalse(amap.isError,str(amap))
                    self.assertEqual(amap.structuredContent['status'],'not_configured')
                    reddit=await client.call_tool('search_reddit_site',{'query':'queue'})
                    self.assertFalse(reddit.isError,str(reddit))
                    self.assertEqual(reddit.structuredContent['status'],'not_configured')
                    unsupported=await client.call_tool('live_search',{'platform':'zhihu','query':'测试','latest':True})
                    self.assertFalse(unsupported.isError,str(unsupported))
                    self.assertEqual(unsupported.structuredContent['status'],'unsupported_filter')
                    response=await client.call_tool('search_trade_signals',{'query':'设计服务',
                        'published_after':'2026-02-01','published_before':'2026-03-01'})
                    self.assertFalse(response.isError,str(response))
                    sample=response.structuredContent['samples'][0]
                    self.assertEqual(sample['amount_text'],'300元')
                    comparison=await client.call_tool('compare_trade_windows',{'query':'设计服务',
                        'published_after':'2026-02-01','published_before':'2026-03-01'})
                    self.assertFalse(comparison.isError,str(comparison))
                    self.assertEqual(comparison.structuredContent['current']['candidate_count'],1)
                    result=await client.call_tool('get_evidence',{'item_ref':sample['item_ref'],
                        'section':sample['evidence_section'],'snapshot_ref':sample['snapshot_ref'],
                        'evidence_id':sample['evidence_id']})
                    self.assertEqual(result.structuredContent['items'][0]['text'],'设计服务报价300元')
            asyncio.run(check())


if __name__ == '__main__':
    unittest.main()
