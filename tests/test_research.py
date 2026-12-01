import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from media_watch import media, reddit, relevance, research
from media_watch.collect import Config, command, Target
from media_watch.mediacrawler import import_export
from media_watch.store import Store

ROOT=Path(__file__).resolve().parents[1]


class Research(TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.store=Store(self.root/'index.sqlite3')
        self.cfg=Config(checkout=str(self.root),python=sys.executable,
                        live_search_platforms=['bili','zhihu'],detail_platforms=['bili','zhihu'])

    def ingest(self,platform,rows,comments=None):
        return self.store.ingest(import_export(platform,rows,comments),candidate_limit=40)['candidates']

    def test_claimed_transaction_review_and_scoped_followup(self):
        from media_watch.models import Batch
        angle=research.Angle(name='番禺实际成交',queries=['番禺租房'],evidence_terms=['元','成交'],
                             trade_signal='claimed_transaction',evidence_sections=['body'])
        plan=research.Plan(question='有没有实际成交的说法',angles=[angle],platforms=['bili'],
                           max_details=0,max_discovery=2)
        job=research.start(self.store,self.cfg,plan)['job_id']
        calls=[]
        def sample(store,cfg,platform,query,*args,**kw):
            calls.append(query)
            line='番禺租房：房源报价3000元。' if len(calls)==1 else '业主说这套房成交价2800元。'
            row={'id':str(len(calls)),'title':'番禺租房 '+str(len(calls)), 'url':'https://example.net/'+str(len(calls)),
                 'coverage':{'body':{'state':'sampled'}},'sections':{'body':[{'id':'b','text':line,'origin':'source'}]}}
            candidates=store.ingest(Batch.model_validate({'source':'mediacrawler-bili','items':[row]}),candidate_limit=10)['candidates']
            return {'status':'ok','items':candidates,'posts_observed':1}
        with patch.object(research.collect,'live_search',side_effect=sample):
            research.step(self.store,self.cfg)
            self.assertEqual(research.status(self.store,job)['evidence_review'][0]['state'],'insufficient_evidence')
            research.step(self.store,self.cfg)
        view=research.status(self.store,job,1)
        self.assertEqual(len(calls),2)
        self.assertEqual(view['tasks'][1]['spec']['adaptive'],'evidence_gap')
        review=view['evidence_review'][0]
        self.assertEqual(review,research.status(self.store,job,30,include_low=True)['evidence_review'][0])
        self.assertEqual((review['posts_with_passage'],review['known_source_local_authors']),(1,0))
        citation=review['citations'][0]
        self.assertIn('成交价2800元',citation['excerpt'])
        with self.store.connect() as db:
            self.assertEqual(json.loads(db.execute('SELECT data FROM evidence WHERE seq=? AND section=?',
                (citation['snapshot_ref'],citation['section'])).fetchone()[0])['id'],citation['evidence_id'])
        self.store.ingest(Batch(source='mediacrawler-bili',items=[],withdrawn_ids=['2']))
        self.assertEqual(research.status(self.store,job)['evidence_review'][0]['citations'],[])

    def test_index_alias_preserves_original_token_fallback_and_actual_transcript(self):
        from media_watch.models import Batch
        items=[{'id':'1','title':'river ferry: closures','url':'https://example.net/1',
            'coverage':{'transcript':{'state':'sampled'}},'sections':{'transcript':[{'id':'cue','text':'The crossing reopened today','origin':'asr','start_ms':1200}]}},
            {'id':'2','title':'boat service reopened','url':'https://example.net/2'}]
        self.store.ingest(Batch.model_validate({'source':'news','items':items}))
        plan=research.Plan(question='Is the ferry open?',angles=[research.Angle(name='crossing',
            queries=['river closures','boat service'],evidence_terms=['reopened'],evidence_sections=['transcript'])])
        job=research.start(self.store,None,plan)['job_id']
        research.step(self.store,None)
        review=research.status(self.store,job)['evidence_review'][0]
        self.assertEqual(review['candidate_count'],2)
        self.assertEqual(review['posts_with_passage'],1)
        self.assertEqual(review['citations'][0]['start_ms'],1200)
        self.assertEqual(review['citations'][0]['origin'],'asr')

    def test_recent_comment_on_old_post_uses_its_own_date_and_author(self):
        from media_watch.models import Batch
        row={'id':'1','url':'https://example.net/1','title':'coffee beans','author_id':'poster',
             'published_at':'2020-01-01T00:00:00Z','coverage':{'comments':{'state':'sampled'}},
             'sections':{'comments':[{'id':'old','origin':'source','text':'fresh aroma','author_id':'first'},
                 {'id':'new','origin':'source','text':'fresh aroma now','author_id':'second',
                 'published_at':'2026-11-23T00:00:00Z'}]}}
        self.store.ingest(Batch.model_validate({'source':'news','items':[row]}))
        plan=research.Plan(question='fresh beans',after='2026-11-01',angles=[research.Angle(
            name='coffee',queries=['coffee'],evidence_terms=['aroma'],evidence_sections=['comments'])])
        job=research.start(self.store,None,plan)['job_id']
        research.step(self.store,None)
        report=research.status(self.store,job)['evidence_review'][0]
        self.assertEqual([c['evidence_id'] for c in report['citations']],['new'])
        self.assertEqual(report['known_source_local_authors'],1)

    def test_withdrawal_removes_embedded_research_data_and_rejects_stale_lead(self):
        from media_watch.models import Batch
        from media_watch.store import dump
        row=self.ingest('bili',[{'video_id':'71','desc':'private example text'}])[0]
        plan=research.Plan(question='private example',angles=[research.Angle(name='example',queries=['private example'])])
        job=research.start(self.store,None,plan)['job_id']
        monitor=research.monitor(self.store,self.cfg,platform='bili',creator='123')['monitor_id']
        with self.store.connect(write=True) as db:
            research._add(db,job,plan.model_dump(),'example',[row],'private example')
            db.execute('INSERT INTO research_monitor_seen VALUES(?,?,?,?)',(monitor,'lane',row['item_ref'],'sig'))
            db.execute('INSERT INTO research_monitor_events(monitor,job,kind,payload) VALUES(?,?,?,?)',
                       (monitor,job,'new_post',dump({'item_ref':row['item_ref'],'excerpt':'private example text'})))
            db.execute('INSERT INTO research_samples VALUES(?,?,?)',('key',time.time()+600,dump(row)))
        self.store.ingest(Batch(source='mediacrawler-bili',items=[],withdrawn_ids=['71']))
        with self.store.connect(write=True) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM research_leads').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM research_monitor_seen').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM research_monitor_events').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM research_samples').fetchone()[0],0)
            research._add(db,job,plan.model_dump(),'example',[row],'private example')
            self.assertEqual(db.execute('SELECT count(*) FROM research_leads').fetchone()[0],0)
        self.assertEqual(self.store.item(row['item_ref'],None)['status'],'withdrawn')

    def test_withdrawal_during_fetch_does_not_recache_stale_result(self):
        from media_watch.models import Batch
        row=self.ingest('bili',[{'video_id':'72','desc':'private example text'}])[0]
        def fetch(*args):
            self.store.ingest(Batch(source='mediacrawler-bili',items=[],withdrawn_ids=['72']))
            return {'status':'ok','posts_observed':1,'items':[row]}
        task={'kind':'discover','platform':'bili'}
        with patch.object(research,'_execute',side_effect=fetch):
            research._cached_execute(self.store,self.cfg,task,{'monitor':None},{'query':'example'})
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM research_samples').fetchone()[0],0)

    def test_expired_worker_cannot_write_leads_or_schedule_followups(self):
        plan=research.Plan(question='coffee',platforms=['bili'],max_details=0,max_discovery=3,
                           angles=[research.Angle(name='coffee',queries=['coffee'])])
        job_id=research.start(self.store,self.cfg,plan)['job_id']
        task=research._claim(self.store,time.time(),slots=1)[0]
        with self.store.connect(write=True) as db:
            job=dict(db.execute('SELECT * FROM research_jobs WHERE id=?',(job_id,)).fetchone())
            db.execute("UPDATE research_tasks SET lease='replacement' WHERE id=?",(task['id'],))
            before=db.execute('SELECT count(*) FROM research_tasks WHERE job=?',(job_id,)).fetchone()[0]
        item=self.ingest('bili',[{'video_id':'stale','desc':'coffee real experience'}])[0]
        research._save_result(self.store,task,job,{'status':'ok','posts_observed':1,'items':[item]})
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM research_leads WHERE job=?',(job_id,)).fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM research_tasks WHERE job=?',(job_id,)).fetchone()[0],before)
            self.assertEqual(db.execute('SELECT lease FROM research_tasks WHERE id=?',(task['id'],)).fetchone()[0],'replacement')

    def test_anonymous_session_label_follows_live_lead_and_guard_history(self):
        from media_watch.collect import _collect
        from media_watch.guard import run_history
        (self.root/'main.py').touch()
        cfg=self.cfg.model_copy(update={'require_saved_login':False,'session_labels':{'bili':'profile_a'}})
        row=self.ingest('bili',[{'video_id':'81','desc':'coffee I tested'}])[0]
        with patch('media_watch.collect._run',return_value={'status':'ok','posts_observed':1,'items':[row]}):
            result=_collect(self.store,cfg,None,Target(platform='bili',mode='search',selector='coffee'),
                            candidate_limit=20,interactive_search=True)
        self.assertEqual(result['session_scope'],'owner_supplied_label_unverified')
        self.assertEqual(run_history(str(self.root),'bili',10)['runs'][0]['session_label'],'profile_a')
        plan=research.Plan(question='coffee',platforms=['bili'],max_details=0,
                           angles=[research.Angle(name='coffee',queries=['coffee'])])
        job_id=research.start(self.store,cfg,plan)['job_id']
        task=research._claim(self.store,time.time(),slots=1)[0]
        with self.store.connect() as db:
            job=dict(db.execute('SELECT * FROM research_jobs WHERE id=?',(job_id,)).fetchone())
        research._save_result(self.store,task,job,result)
        origin=research.status(self.store,job_id)['selected'][0]['origins'][0]
        self.assertEqual(origin['session_label'],'profile_a')
        self.assertEqual(origin['session_scope'],'owner_supplied_label_unverified')
        with self.assertRaises(ValueError):
            Config(checkout=str(self.root),python=sys.executable,session_labels={'bili':'cookie=secret'})

    def test_discovery_budget_covers_sources_before_repeating_and_reports_gaps(self):
        angles=[research.Angle(name='first',queries=['one']),research.Angle(name='second',queries=['two'])]
        plan=research.Plan(question='test',angles=angles,platforms=['bili','zhihu'],
                           api_search_sources=['youtube','reddit'],max_discovery=4,max_details=0)
        job=research.start(self.store,self.cfg,plan)['job_id']
        view=research.status(self.store,job)
        self.assertEqual({t['platform'] for t in view['tasks']},{'bili','zhihu','youtube-api','reddit-api'})
        self.assertEqual(view['unscheduled_sources'],[])
        small=plan.model_copy(update={'max_discovery':2})
        job=research.start(self.store,self.cfg,small)['job_id']
        view=research.status(self.store,job)
        self.assertEqual({s['platform'] for s in view['unscheduled_sources']},{'youtube-api','reddit-api'})
        with self.store.connect(write=True) as db:
            db.execute("UPDATE research_tasks SET status='done' WHERE job=?",(job,))
            record=db.execute('SELECT * FROM research_jobs WHERE id=?',(job,)).fetchone()
        research._finish(self.store,record,json.loads(record['plan']),time.time())
        self.assertEqual(research.status(self.store,job)['status'],'partial')

    def test_official_api_search_runs_in_research_and_preserves_gaps(self):
        from media_watch.models import Batch
        from media_watch import youtube, reddit_search
        plan=research.Plan(question='agent security',api_search_sources=['youtube','reddit'],max_details=0,
            angles=[research.Angle(name='security',queries=['agent security'])])
        job=research.start(self.store,self.cfg,plan)['job_id']
        def youtube_sample(store,query,limit):
            candidates=store.ingest(Batch.model_validate({'source':'youtube-search','items':[
                {'id':'abc12345678','title':'agent security firsthand','url':'https://www.youtube.com/watch?v=abc12345678',
                 'sections':{'body':[{'id':'description','text':'agent security tested','origin':'source'}]},
                 'coverage':{'body':{'state':'sampled'}}}]}),candidate_limit=limit)['candidates']
            return {'status':'ok','posts_observed':1,'candidates':candidates,'scope':'youtube_search_one_page',
                    'not_covered':['video_speech','comments']}
        with patch.object(youtube,'search',side_effect=youtube_sample),patch.object(reddit_search,'search',return_value={
                'status':'not_configured','reason':'reddit_oauth_token_and_user_agent_required','items':[]}):
            for _ in range(3): research.step(self.store,self.cfg)
        view=research.status(self.store,job)
        self.assertFalse(view['index_only'])
        self.assertEqual(view['status'],'partial')
        self.assertEqual(view['candidate_count'],1)
        self.assertEqual(view['selected'][0]['source'],'youtube-search')
        task=next(t for t in view['tasks'] if t['platform']=='reddit-api')
        self.assertEqual(task['result']['status'],'not_configured')
        self.assertEqual(task['status'],'gap')
        yt=next(t for t in view['tasks'] if t['platform']=='youtube-api')
        self.assertIn('video_speech',yt['result']['not_covered'])

    def test_api_only_research_does_not_require_mc_configuration(self):
        from media_watch import youtube
        plan=research.Plan(question='queue',api_search_sources=['youtube'],max_details=0,
                           angles=[research.Angle(name='queue',queries=['queue'])])
        scheduled=research.start(self.store,None,plan)
        self.assertEqual(scheduled['status'],'queued')
        domestic=research.start(self.store,self.cfg,plan.model_copy(update={'platforms':['bili']}))['job_id']
        with patch.object(youtube,'search',return_value={'status':'ok','posts_observed':0,'candidates':[]}):
            research.step(self.store,None)
        self.assertEqual(research.status(self.store,scheduled['job_id'])['status'],'finished')
        self.assertEqual(research.status(self.store,domestic)['status'],'queued')
        self.assertEqual(research.start(self.store,None,plan.model_copy(update={'platforms':['bili']}))['status'],'not_configured')

    def test_api_pagination_respects_budget_and_repeated_cursor(self):
        from media_watch import youtube
        plan=research.Plan(question='agent security',api_search_sources=['youtube'],max_details=0,max_discovery=3,
            angles=[research.Angle(name='security',queries=['agent security'])])
        job=research.start(self.store,self.cfg,plan)['job_id']
        calls=[]
        def sample(store,query,limit,page_token=None):
            calls.append(page_token)
            return {'status':'ok','posts_observed':0,'candidates':[],
                    'next_page_token':'next' if page_token is None else 'next'}
        with patch.object(youtube,'search',side_effect=sample):
            for _ in range(4): research.step(self.store,self.cfg)
        view=research.status(self.store,job)
        self.assertEqual(calls,[None,'next'])
        self.assertEqual(len(view['tasks']),2)
        self.assertEqual(view['tasks'][1]['spec']['page'],2)
        self.assertEqual(view['tasks'][1]['result']['pagination'],'repeated_page_cursor')

    def test_api_marketing_results_trigger_bounded_quality_followup(self):
        from media_watch import youtube
        from media_watch.models import Batch
        plan=research.Plan(question='coffee machine',api_search_sources=['youtube'],max_details=0,max_discovery=2,
            angles=[research.Angle(name='coffee machine',queries=['coffee machine'],kind='experience')])
        job=research.start(self.store,None,plan)['job_id']
        calls=[]
        def sample(store,query,limit,**options):
            calls.append(query)
            posts=[{'id':f'video{i:06d}', 'title':'coffee machine buy now link in bio',
                    'url':f'https://www.youtube.com/watch?v=video{i:06d}'} for i in range(2)]
            if 'firsthand' in query:
                posts=[{'id':'personal001','title':'coffee machine I tested drawbacks',
                        'url':'https://www.youtube.com/watch?v=personal001'}]
            candidates=store.ingest(Batch.model_validate({'source':'youtube-search','items':posts}),candidate_limit=limit)['candidates']
            return {'status':'ok','posts_observed':len(posts),'candidates':candidates}
        with patch.object(youtube,'search',side_effect=sample):
            for _ in range(4): research.step(self.store,None)
        self.assertEqual(calls,['coffee machine','coffee machine firsthand experience'])
        view=research.status(self.store,job)
        self.assertEqual(len(view['tasks']),2)
        self.assertEqual(view['tasks'][0]['result']['pagination'],'quality_followup_scheduled')
        self.assertTrue(any('I tested' in row['title'] for row in view['selected']))

    def test_reddit_monitor_uses_new_sort(self):
        from media_watch import reddit_search
        with patch.object(reddit_search,'search',return_value={'status':'ok'}) as search:
            research._execute(self.store,self.cfg,{'kind':'api_search','platform':'reddit-api'},
                              {'monitor':'id'},{'query':'housing'})
        search.assert_called_once_with(self.store,'housing',20,sort='new')

    def test_youtube_research_schedules_comment_sample(self):
        from media_watch.models import Batch, Coverage, Evidence
        from media_watch import youtube
        plan=research.Plan(question='coffee experience',api_search_sources=['youtube'],max_details=1,comments=5,
            angles=[research.Angle(name='experience',queries=['coffee experience'])])
        job=research.start(self.store,self.cfg,plan)['job_id']
        def sample(store,query,limit):
            batch=Batch.model_validate({'source':'youtube-search','items':[{'id':'abcde123456',
                'url':'https://www.youtube.com/watch?v=abcde123456','title':'coffee experience firsthand',
                'sections':{'body':[{'id':'body','text':'coffee experience I tested','origin':'source'}]},
                'coverage':{'body':{'state':'sampled'}}}]})
            return {'status':'ok','posts_observed':1,'candidates':store.ingest(batch,candidate_limit=20)['candidates']}
        def comment_sample(store,ref,limit):
            item=store.item(ref,None)
            def update(record):
                record.sections['comments']=[Evidence(id='c1',text='Useful detail',origin='source')]
                record.coverage['comments']=Coverage(state='sampled')
                return record
            store.enrich(item['source'],item['native_id'],update)
            return {'status':'ok','item_ref':ref,'snapshot_ref':store.item(ref,None)['snapshot_ref'],
                    'comments_observed':1,'not_covered':['all_comments']}
        with patch.object(youtube,'search',side_effect=sample),patch.object(youtube,'comments',side_effect=comment_sample):
            for _ in range(4): research.step(self.store,self.cfg)
        view=research.status(self.store,job)
        self.assertEqual(view['selected'][0]['evidence_state'],'comments_sampled')
        task=next(t for t in view['tasks'] if t['kind']=='youtube_comments')
        self.assertEqual(task['result']['comments_observed'],1)
        self.assertEqual(self.store.page(view['selected'][0]['item_ref'],'comments',None,20,None)['items'][0]['text'],'Useful detail')

    def test_youtube_thread_monitor_tracks_only_returned_comment_ids(self):
        from media_watch.models import Batch, Coverage, Evidence
        from media_watch import youtube
        item=Batch.model_validate({'source':'youtube-search','items':[{'id':'abcde123456','title':'demo',
            'url':'https://www.youtube.com/watch?v=abcde123456','sections':{},'coverage':{}}]})
        ref=self.store.ingest(item,candidate_limit=1)['candidates'][0]['item_ref']
        monitor=research.monitor(self.store,None,thread=ref)['monitor_id']
        sampled=['c1']
        def comments(store,ref,limit):
            current=store.item(ref,None)
            def update(record):
                record.sections['comments']=[Evidence(id=x,text='comment '+x,origin='source',
                    published_at='2026-01-01T00:00:00Z') for x in sampled]
                record.coverage['comments']=Coverage(state='sampled')
                return record
            store.enrich(current['source'],current['native_id'],update)
            return {'status':'ok','posts_observed':1,'comment_sample_exported':True,
                    'comment_sample_ids':sampled.copy(),'comments_observed':len(sampled)}
        def cycle():
            with self.store.connect(write=True) as db:
                db.execute('UPDATE research_monitors SET next_at=0 WHERE id=?',(monitor,))
            research.step(self.store,None)
        with patch.object(youtube,'comments',side_effect=comments):
            cycle()
            first=research.monitor_updates(self.store,monitor,None,20)
            self.assertEqual([x['event'] for x in first['events']],['baseline','cycle'])
            sampled.append('c2')
            cycle()
            second=research.monitor_updates(self.store,monitor,first['next_cursor'],20)
            self.assertEqual(second['events'][0]['event'],'new_comment')
            self.assertEqual(second['events'][0]['id'],'c2')
            self.assertEqual(research.delete_monitor(self.store,monitor)['status'],'deleted')
            self.assertEqual(research.monitor_updates(self.store,monitor,None,20)['status'],'not_found')
            self.assertEqual(self.store.item(ref,None)['status'],'ok')
            self.assertEqual(research.delete_monitor(self.store,monitor)['status'],'not_found')

    def test_xhs_research_schedules_same_run_comment_sampling(self):
        cfg=Config(checkout=str(self.root),python=sys.executable,live_search_platforms=['xhs'])
        plan=research.Plan(question='成都租房',platforms=['xhs'],max_discovery=3,max_details=1,comments=5,
                           angles=[research.Angle(name='体验',queries=['成都租房'],kind='experience')])
        job=research.start(self.store,cfg,plan)['job_id']
        post={'note_id':'abcd1234abcd1234abcd1234','desc':'成都租房自费实测体验'}
        def discover(store,cfg,platform,query,*args,**kwargs):
            return {'status':'ok','posts_observed':1,'items':self.ingest('xhs',[post])}
        def evidence(store,cfg,query,comments,media,**kwargs):
            rows=self.ingest('xhs',[post],[{'note_id':post['note_id'],'comment_id':'comment1','content':'真实租房反馈'}])
            return {'status':'partial','posts_observed':1,'items':rows,'comments_observed':1,
                    'comment_sample_exported':True,'comment_item_refs':[rows[0]['item_ref']]}
        with patch.object(research.collect,'live_search',side_effect=discover), \
             patch.object(research.collect,'xhs_search_evidence',side_effect=evidence) as sampler:
            for _ in range(6): research.step(self.store,cfg)
        view=research.status(self.store,job)
        self.assertEqual(sampler.call_count,1)
        self.assertEqual(view['selected'][0]['evidence_state'],'comments_sampled')
        self.assertEqual(self.store.page(view['selected'][0]['item_ref'],'comments',None,20,None)['items'][0]['text'],'真实租房反馈')
        self.assertLessEqual(sum(t['kind'] in ('discover','reddit','api_search','xhs_evidence') for t in view['tasks']),3)

    def test_xhs_indexed_thread_is_not_scheduled_without_retained_access_parameters(self):
        cfg=Config(checkout=str(self.root),python=sys.executable,live_search_platforms=['xhs'],detail_platforms=['xhs'])
        ref=self.ingest('xhs',[{'note_id':'abcd1234abcd1234abcd1234','desc':'example'}])[0]['item_ref']
        result=research.monitor(self.store,cfg,thread=ref)
        self.assertEqual(result['status'],'unsupported')
        self.assertEqual(result['reason'],'xhs_access_parameters_not_retained_for_monitoring')

    def test_xhs_missing_comment_export_is_reported_as_gap(self):
        cfg=Config(checkout=str(self.root),python=sys.executable,live_search_platforms=['xhs'])
        plan=research.Plan(question='成都租房',platforms=['xhs'],max_discovery=3,max_details=1,comments=5,
                           angles=[research.Angle(name='体验',queries=['成都租房'],kind='experience')])
        job=research.start(self.store,cfg,plan)['job_id']
        post={'note_id':'abcd1234abcd1234abcd1234','desc':'成都租房自费实测体验'}
        def discover(*args,**kwargs):
            return {'status':'ok','posts_observed':1,'items':self.ingest('xhs',[post])}
        def evidence(*args,**kwargs):
            return {'status':'partial','posts_observed':1,'items':self.ingest('xhs',[post]),
                    'comments_observed':0,'comment_sample_exported':False}
        with patch.object(research.collect,'live_search',side_effect=discover), \
             patch.object(research.collect,'xhs_search_evidence',side_effect=evidence):
            for _ in range(6): research.step(self.store,cfg)
        view=research.status(self.store,job)
        task=next(t for t in view['tasks'] if t['kind']=='xhs_evidence')
        self.assertEqual(task['status'],'gap')
        self.assertIn('comment_sample_not_verified',task['result']['evidence_gaps'])
        self.assertEqual(view['status'],'partial')

    def test_official_api_topic_monitor_baselines_then_observes_new_post(self):
        from media_watch.models import Batch
        from media_watch import youtube
        plan=research.Plan(question='agent security',api_search_sources=['youtube'],max_details=0,
            angles=[research.Angle(name='security',queries=['agent security'])])
        monitor=research.monitor(self.store,self.cfg,plan=plan)['monitor_id']
        videos=['abc12345678']
        def sample(store,query,limit,order='relevance'):
            self.assertEqual(order,'date')
            batch=Batch.model_validate({'source':'youtube-search','items':[
                {'id':i,'title':'agent security tested','url':'https://www.youtube.com/watch?v='+i,
                 'sections':{'body':[{'id':'description','text':'agent security firsthand tested','origin':'source'}]},
                 'coverage':{'body':{'state':'sampled'}}} for i in videos]})
            return {'status':'ok','posts_observed':len(videos),'candidates':store.ingest(batch,candidate_limit=20)['candidates']}
        def cycle():
            with self.store.connect(write=True) as db:
                db.execute('UPDATE research_monitors SET next_at=0 WHERE id=?',(monitor,))
            research.step(self.store,self.cfg)
        with patch.object(youtube,'search',side_effect=sample):
            cycle()
            first=research.monitor_updates(self.store,monitor,None,20)
            self.assertEqual([event['event'] for event in first['events']],['baseline','cycle'])
            videos.append('def12345678')
            cycle()
            second=research.monitor_updates(self.store,monitor,first['next_cursor'],20)
            self.assertEqual(second['events'][0]['event'],'post_discovered')  # no publication time proves novelty

    def test_marketing_page_adapts_and_retains_independent_firsthand_evidence(self):
        question=research.Plan(question='北海海鲜市场怎么买',angles=[research.Angle(name='实测',queries=['北海海鲜市场'],kind='experience')],
                               max_discovery=6,max_details=1,platforms=['bili','zhihu'])
        job=research.start(self.store,self.cfg,question)['job_id']
        calls=[]
        ad=[{'video_id':str(i),'desc':f'北海海鲜市场限时优惠 第{i}期 下单 主页链接','creator_hash':'ad'} for i in range(1,21)]
        original='北海海鲜市场自费实测，核对了收据，摊位计价按斤，带走前最好复称。'
        def sample(store,cfg,p,q,*args,**kw):
            calls.append((p,q))
            if p=='zhihu':
                return {'status':'login_required','reason':'login_required'}
            rows=self.ingest(p,[{'video_id':'21','desc':original,'creator_hash':'owner'}]) if '自费' in q else self.ingest(p,ad)
            return {'status':'ok','items':rows,'posts_observed':len(rows),'has_more':False}
        def detail(store,cfg,ref,*args,**kwargs):
            return {'status':'partial','posts_observed':1,'item':store.item(ref,None)}
        with patch.object(research.collect,'live_search',side_effect=sample),patch.object(research.collect,'fetch_detail',side_effect=detail):
            for _ in range(8):
                research.step(self.store,self.cfg)
        view=research.status(self.store,job)
        self.assertIn(('bili','北海海鲜市场 自费 实测'),calls)
        self.assertEqual(view['quality_counts']['promo_likely'],20)
        self.assertEqual([v['title'] for v in view['selected']],[original])
        review=research.status(self.store,job,40,include_low=True)
        self.assertTrue(any(x['quality']['label']=='promo_likely' for x in review['selected']))
        self.assertEqual(view['coverage'],review['coverage'])
        self.assertEqual(view['selected'][0]['evidence_state'],'detail_observed')
        self.assertEqual(view['status'],'partial')
        self.assertTrue(any(t['platform']=='zhihu' and t['status']=='gap' for t in view['tasks']))
        self.assertTrue(view['no_full_site_claim'])

    def test_independent_results_ignore_likes_and_group_reposts(self):
        shared='北海海鲜市场自费实测我买了三斤海鲜并拿到收据，建议在现场保留图片，回到住处后重新核对。'
        base={'title':'北海海鲜市场实测','body_preview':shared,'facets':['体验'],'author_id':'x','url':'https://example.net/a'}
        rows=[]
        for ref,src,text,likes in [('a','bili',shared,1),('b','xhs',shared,100000),
                                  ('c','wb','北海海鲜市场我买了海鱼，踩坑复盘，账单计算不一致。',2)]:
            row={**base,'item_ref':ref,'source':src,'body_preview':text,'url':'https://example.net/'+ref,'likes':likes}
            row['quality']=relevance.assess(row,['北海海鲜市场'],'体验')
            rows.append(row)
        chosen=relevance.shortlist(rows)
        self.assertEqual(len(chosen),2)
        self.assertEqual(sum(len(r['possible_copies']) for r in chosen),1)
        for r in rows: r['likes']=999999-r['likes']
        self.assertEqual([r['item_ref'] for r in chosen],[r['item_ref'] for r in relevance.shortlist(rows)])

    def test_creator_baseline_resume_and_missing_sample(self):
        ident=research.monitor(self.store,self.cfg,platform='bili',creator='https://space.bilibili.com/999/video')['monitor_id']
        current=[{'video_id':'1','desc':'旧视频','create_time':1795600000}]
        unavailable=False
        def sample(*args,**kw):
            if unavailable:
                return {'status':'login_required','reason':'no session'}
            rows=self.ingest('bili',current)
            return {'status':'partial','posts_observed':len(rows),'items':rows}
        def poll_cycle():
            with self.store.connect(write=True) as db:
                db.execute('UPDATE research_monitors SET next_at=0 WHERE id=?',(ident,))
                db.execute('UPDATE research_samples SET expires=0')
            research.step(Store(self.store.path),self.cfg)
        with patch.object(research.collect,'creator_sample',side_effect=sample):
            poll_cycle()
            first=research.monitor_updates(self.store,ident,None,20)
            self.assertEqual([r['event'] for r in first['events']],['baseline','cycle'])
            current.append({'video_id':'2','desc':'新视频','create_time':1795650000})
            poll_cycle()
            second=research.monitor_updates(self.store,ident,first['next_cursor'],20)
            self.assertEqual([r['event'] for r in second['events']],['new_post','cycle'])
            poll_cycle()
            third=research.monitor_updates(self.store,ident,second['next_cursor'],20)
            self.assertEqual(third['events'][0]['kind'],'no_changes_in_sample')
            unavailable=True
            poll_cycle()
            fourth=research.monitor_updates(self.store,ident,third['next_cursor'],20)
            self.assertEqual(fourth['events'][0]['kind'],'sample_incomplete')

    def test_discussion_baseline_then_creator_reply_and_unverified_empty(self):
        post={'video_id':'8','desc':'租房合同','creator_hash':'author'}
        ref=self.ingest('bili',[post])[0]['item_ref']
        ident=research.monitor(self.store,self.cfg,thread=ref)['monitor_id']
        comments=[{'video_id':'8','comment_id':'one','content':'普通讨论','creator_hash':'other','create_time':1795600000}]
        def run(*args,**kw):
            self.ingest('bili',[post],comments)
            return {'status':'partial','posts_observed':1,'comment_sample_exported':bool(comments)}
        def cycle():
            with self.store.connect(write=True) as db:
                db.execute('UPDATE research_monitors SET next_at=0 WHERE id=?',(ident,))
            research.step(self.store,self.cfg)
        with patch.object(research.collect,'fetch_detail',side_effect=run):
            cycle()
            base=research.monitor_updates(self.store,ident,None,20)
            comments.append({'video_id':'8','comment_id':'two','parent_comment_id':'one','content':'我更正了总价',
                             'creator_hash':'author','create_time':1795650000})
            cycle()
            second=research.monitor_updates(self.store,ident,base['next_cursor'],20)
            self.assertEqual(second['events'][0]['event'],'new_comment')
            self.assertTrue(second['events'][0]['is_creator'])
            pinned=self.store.discussion(ref,None,10,None,creator_only=True)
            self.assertEqual([x['id'] for x in pinned['items']],['two'])
            self.assertEqual(pinned['items'][0]['parent_id'],'one')
            search=self.store.sampled_comments('mediacrawler-bili',pinned['items'][0]['author_id'],'更正',10,None)
            self.assertEqual(search['items'][0]['comment']['id'],'two')
            comments.clear()
            cycle()
            last=research.monitor_updates(self.store,ident,second['next_cursor'],20)
            self.assertEqual(last['events'][0]['kind'],'sample_incomplete')

    def test_current_comment_window_is_not_hidden_by_retained_history(self):
        post={'video_id':'12','desc':'租房合同'}
        old=[{'video_id':'12','comment_id':str(i),'content':f'此前留言 {i}'} for i in range(100)]
        ref=self.ingest('bili',[post],old)[0]['item_ref']
        self.ingest('bili',[post],[{'video_id':'12','comment_id':'new','content':'刚发的补充'}])
        observed=research._thread_observations(self.store,ref,ids=['new'])
        self.assertEqual([(row[0],row[2]['excerpt']) for row in observed],[('new','刚发的补充')])

    def test_theme_monitor_applies_time_window_and_keeps_partial_gap(self):
        plan=research.Plan(question='近期租房合同',after='2026-11-20',max_details=0,max_discovery=1,
            platforms=['bili'],angles=[research.Angle(name='租房合同',queries=['租房合同'])])
        ident=research.monitor(self.store,self.cfg,plan=plan)['monitor_id']
        sample=[{'video_id':'1','desc':'租房合同实测','create_time':1795600000}]
        partial=False
        def run(*args,**kw):
            rows=self.ingest('bili',sample)
            return {'status':'partial' if partial else 'ok','items':rows,'posts_observed':len(rows),
                    'reason':'http_budget' if partial else None}
        def cycle():
            with self.store.connect(write=True) as db:
                db.execute('UPDATE research_monitors SET next_at=0 WHERE id=?',(ident,))
                db.execute('DELETE FROM research_samples')
            research.step(self.store,self.cfg)
        with patch.object(research.collect,'live_search',side_effect=run):
            cycle()
            base=research.monitor_updates(self.store,ident,None,20)
            sample.extend([{'video_id':'2','desc':'租房合同旧资料','create_time':1600000000},
                           {'video_id':'3','desc':'租房合同新记录','create_time':1795650000}])
            partial=True
            cycle()
            events=research.monitor_updates(self.store,ident,base['next_cursor'],20)['events']
        self.assertEqual([e['event'] for e in events],['new_post','cycle'])
        self.assertEqual(events[0]['observed_title'],'租房合同新记录')
        self.assertEqual(events[1]['kind'],'sample_incomplete')

    def test_reddit_fixture_to_mcp_research(self):
        self.store.ingest(reddit.batch_for('Python',(ROOT/'examples/reddit-demo.atom').read_bytes(),demo=True))
        async def exercise():
            process=StdioServerParameters(command=sys.executable,args=['-E','-m','media_watch','--db',str(self.store.path),'serve'],cwd=str(ROOT))
            async with stdio_client(process) as (rec,send), ClientSession(rec,send) as client:
                await client.initialize()
                answer=await client.call_tool('start_research',{'plan':{'question':'Compare Python queues','max_details':0,
                    'angles':[{'name':'Python notification queue','queries':['Python notification queue']} ]}})
                self.assertFalse(answer.isError,answer)
                job=answer.structuredContent['job_id']
                with anyio.fail_after(12):
                    while True:
                        response=await client.call_tool('get_research',{'job_id':job})
                        self.assertFalse(response.isError,response)
                        data=response.structuredContent
                        if data['status']!='queued': break
                        await anyio.sleep(.3)
                self.assertEqual(data['status'],'finished')
                self.assertEqual(data['selected'][0]['source'],'reddit-demo-python')
                self.assertTrue(any(match.get('origin')=='source' for match in data['selected'][0]['matches']))
        anyio.run(exercise)

    def test_reddit_only_research_and_community_monitor(self):
        cfg=Config(reddit_communities=['Python'])
        ident=research.monitor(self.store,cfg,community='r/Python')['monitor_id']
        self.assertEqual(research.monitor(self.store,cfg,community='Other')['status'],'not_configured')
        def entry(post,date,body):
            return (f'<entry><id>t3_{post}</id><title>Python notification queue {post}</title>'
                    f'<link href="https://www.reddit.com/r/Python/comments/{post}/example/"/>'
                    f'<published>{date}T00:00:00Z</published><content>{body}</content></entry>')
        def feed(*entries):
            return ('<feed xmlns="http://www.w3.org/2005/Atom">'+''.join(entries)+'</feed>').encode()
        old=entry('aaa','2026-11-25','Python notification queue firsthand experience')
        new=entry('bbb','2026-11-26','Python notification queue: I tested a second approach')
        url='https://www.reddit.com/r/python/new/.rss'
        deny=HTTPError(url,403,'Forbidden',{},None)
        with patch.object(reddit,'https_get',side_effect=[feed(old),feed(old,new),deny]) as get:
            research.step(self.store,cfg)
            baseline=research.monitor_updates(self.store,ident,None,20)
            self.assertEqual([e['event'] for e in baseline['events']],['baseline','cycle'])
            self.assertEqual(baseline['events'][0]['observed'],1)
            self.assertEqual(research.reddit_status(self.store)['status'],'cooldown')
            with self.store.connect(write=True) as db:
                db.execute('UPDATE research_monitors SET next_at=0')
                db.execute('UPDATE research_source_guard SET blocked_until=0')
                db.execute('UPDATE reddit_api_state SET last_at=0')
            research.step(self.store,cfg)
            delta=research.monitor_updates(self.store,ident,baseline['next_cursor'],20)
            self.assertEqual([e['event'] for e in delta['events']],['new_post','cycle'])
            self.assertTrue(delta['events'][0]['url'].endswith('/bbb/'))
            self.ingest('bili',[{'video_id':'500','title':'Python notification queue','desc':'Python notification queue'}])
            with self.store.connect(write=True) as db:
                db.execute('UPDATE research_source_guard SET blocked_until=0')
                db.execute('UPDATE reddit_api_state SET last_at=0')
            plan=research.Plan(question='How do Python queues work?',reddit_communities=['r/Python'],
                angles=[research.Angle(name='notification queue',queries=['Python notification queue'])],max_details=0)
            job=research.start(self.store,cfg,plan)['job_id']
            research.step(self.store,cfg)
            view=research.status(self.store,job)
            self.assertEqual(view['status'],'partial')
            self.assertEqual({x['source'] for x in view['selected']},{'reddit-python'})
            self.assertEqual([t['platform'] for t in view['tasks']],['reddit'])
            self.assertEqual(research.reddit_status(self.store)['status'],'paused')
            self.assertEqual(research.reddit_sample(self.store,'python')['status'],'paused')
            self.assertEqual([c.args[0] for c in get.call_args_list],[url]*3)

    def test_media_manifest_separates_local_file_and_link(self):
        row=self.ingest('dy',[{'aweme_id':'20','desc':'音频试验','music_download_url':'https://example.org/audio.mp3?token=secret'}])[0]
        view=media.manifest(self.store,row['item_ref'])
        self.assertEqual(view['status'],'ok')
        self.assertEqual([(a['state'],a['url']) for a in view['assets']],
                         [('reference_only','https://example.org/audio.mp3')])
        file=self.root/'field-notes.txt'
        file.write_text('offline fixture')
        attachment=media.attach_file(self.store,row['item_ref'],file)
        view=media.manifest(self.store,row['item_ref'])
        self.assertEqual(attachment['status'],'ok')
        self.assertTrue(any(a['kind']=='document' and a['state']=='local_file' for a in view['assets']))
        excerpt=media.document_excerpt(self.store,row['item_ref'],attachment['evidence_id'],1)
        self.assertEqual(excerpt['excerpt'],'offline fixture')

    def test_rendered_video_yields_a_real_timed_mp3(self):
        ffmpeg=shutil.which('ffmpeg')
        if not ffmpeg:
            self.skipTest('FFmpeg not installed')
        video=self.root/'av.mp4'
        subprocess.run([ffmpeg,'-v','error','-f','lavfi','-i','color=black:size=32x32:rate=12',
                        '-f','lavfi','-i','sine=frequency=800','-t','2','-c:v','mpeg4','-c:a','aac',str(video)],
                       check=True,timeout=12)
        ref=self.ingest('bili',[{'video_id':'40','desc':'测试视频'}])[0]['item_ref']
        recorded=media.attach_file(self.store,ref,video)
        output=media.extract_audio(self.store,ref,recorded['evidence_id'],0,1)
        self.assertEqual((output['status'],output['kind']),('ok','audio'))
        extracted=next(a for a in media.manifest(self.store,ref)['assets'] if a['evidence_id']==output['evidence_id'])
        self.assertEqual((extracted['state'],extracted['source_window_ms']),('local_file',[0,1000]))

    def test_seven_creator_selector_types_are_validated(self):
        examples={'bili':'https://space.bilibili.com/123/video','dy':'https://www.douyin.com/user/abcdefghijkl',
                  'xhs':'abcdefabcdefabcdefabcdef','wb':'https://weibo.com/u/12345','ks':'creator1234',
                  'tieba':'https://tieba.baidu.com/home/main?id=portrait-1','zhihu':'https://www.zhihu.com/people/a-b/answers'}
        for p,profile in examples.items():
            with self.subTest(platform=p):
                val=research.selector(p,profile)
                self.assertIsNotNone(val)
                self.assertEqual(Target(platform=p,mode='creator',selector=val).selector,val)
                self.assertIsNone(research.selector(p,'https://example.com/u/123'))
        args=command(self.cfg,Target(platform='zhihu',mode='search',selector='实测'),self.root,search_page=3)
        self.assertEqual(args[args.index('--start')+1],'3')
