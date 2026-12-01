"""Regression tests for guard accounting, evidence quality, and durable operation."""
import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch

import anyio

from media_watch import bili_jobs, collect, maintenance, relevance, research
from media_watch.guard import Limits, State, locked_state, run_history
from media_watch.models import Batch
from media_watch.store import MIGRATIONS, SCHEMA_V1, Store, dump


class Runtime(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.store=Store(self.root/"db.sqlite3")
        self.cfg=collect.Config(checkout=str(self.root),python=sys.executable,deadline_seconds=10,
                                require_saved_login=False,
                                limits=Limits(max_httpx_requests_per_run=6),
                                targets={"sample":collect.Target(platform="wb",mode="search",selector="ferry",posts=5)},
                                live_search_platforms=["wb","xhs","bili"])

    def upstream(self, code):
        (self.root/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
        (self.root/"main.py").write_text(code)
        return collect.collect(self.store,self.cfg,"sample")

    def history(self):
        return run_history(self.cfg.checkout,"wb",1)["runs"][0]

    def test_sync_and_async_share_cap_and_observe_other_stack(self):
        (self.root/"requests.py").write_text("def request(): return 200\n")
        result=self.upstream("""
import asyncio,httpx
import requests
assert requests.request()==200
with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200))) as c:
    for i in range(4):
        c.get("https://m.weibo.cn/demo")
async def go():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200))) as c:
        for i in range(5):
            await c.get("https://m.weibo.cn/demo")
asyncio.run(go())
""")
        self.assertEqual(result["status"],"request_budget_reached")
        self.assertEqual(self.history()["httpx_sends"],6)
        self.assertEqual(self.history()["httpx_charged"],6)
        self.assertEqual(self.history()["httpx_count_accuracy"],"exact")
        self.assertIn("requests",self.history()["non_httpx_stack"])
        self.assertIn("browser_and_other_network_clients",result["unmetered_network"])

    def test_sync_httpx_refusal_stops(self):
        result=self.upstream("""
import httpx
with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(429,headers={"Retry-After":"1200"}))) as c:
    c.get("https://m.weibo.cn/demo")
""")
        self.assertEqual(result["status"],"rate_limited")
        self.assertEqual(result["platform_retry_after_seconds"],1200)
        self.assertEqual(self.history()["httpx_sends"],1)

    def test_timeout_sends_are_retained(self):
        result=self.upstream("""
import httpx,time
with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200))) as c:
    c.get("https://m.weibo.cn/demo")
time.sleep(30)
""")
        self.assertEqual(result["status"],"timeout")
        self.assertEqual(self.history()["httpx_sends"],1)
        self.assertEqual(self.history()["httpx_count_accuracy"],
                         "lower_bound" if os.name=="nt" else "exact")

    def test_sigkill_preserves_progress_and_charges_cap(self):
        result=self.upstream("""
import httpx,os,signal
with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200))) as c:
    c.get("https://m.weibo.cn/demo")
os._exit(137)
""")
        self.assertEqual(result["reason"],"crawler_exit")
        self.assertEqual(self.history()["httpx_sends"],1)
        self.assertEqual(self.history()["httpx_charged"],6)
        self.assertEqual(self.history()["httpx_count_accuracy"],"lower_bound")

    def test_active_export_is_not_pruned(self):
        stale=self.root/"mc-run-oldstale"
        live=self.root/"mc-run-stillrun"
        incoming=self.root/"mc-run-youngone"
        unrelated=self.root/"mc-run-my-archive"
        for path in (stale,live,incoming,unrelated):
            path.mkdir(mode=0o700)
        cutoff=time.time()-collect.STALE_EXPORT_SECONDS-10
        for path in (stale,live,unrelated):
            os.utime(path,(cutoff,cutoff))
        with collect.compat.export_lease(live):
            collect.cleanup_stale_exports(self.store)
            self.assertTrue(live.exists())
            self.assertFalse(stale.exists())
            self.assertTrue(incoming.exists())
            self.assertTrue(unrelated.exists())
        collect.cleanup_stale_exports(self.store)
        self.assertFalse(live.exists())

    def test_unrelated_run_does_not_consume_followup(self):
        with locked_state(self.cfg.checkout) as (state,save):
            state.followups["wb"]={"expires":time.time()+120,"refs":["chosen"]}
            save()
        with patch.object(collect,"_run",return_value={"status":"ok"}):
            collect.collect(self.store,self.cfg,"sample")
        with locked_state(self.cfg.checkout) as (state,_):
            self.assertEqual(state.followups["wb"]["refs"],["chosen"])

    def test_single_slot_explicitly_reserves(self):
        now=time.time()
        limits=Limits(max_platform_runs_per_hour=1)
        self.assertEqual(State().check("wb",now,limits,background=True)["reason"],"single_slot_reserved_for_interactive")
        self.assertIsNone(State().check("wb",now,limits,background=False))
        self.assertIsNone(State().check("wb",now,limits.model_copy(update={"allow_background_on_single_slot":True}),background=True))

    def test_research_adapters_and_result_failures_do_not_drop_other_lane(self):
        plan=research.Plan(question="ferry",angles=[research.Angle(name="ferry",queries=["ferry"])],
                           platforms=["xhs","wb"],max_details=0)
        job=research.start(self.store,self.cfg,plan)["job_id"]
        def sample(store,cfg,task,*args):
            if task["platform"]=="xhs":
                raise KeyError("upstream private value")
            return {"status":"partial","posts_observed":1,"items":[{"missing":"required ref"}]}
        with patch.object(research,"_cached_execute",side_effect=sample):
            research.step(self.store,self.cfg)
        out=research.status(self.store,job)
        self.assertEqual(out["status"],"partial")
        self.assertEqual([t["status"] for t in out["tasks"]],["gap","gap"])
        self.assertEqual([t["result"]["reason"] for t in out["tasks"]],["worker_error","worker_error"])
        self.assertNotIn("upstream private value",dump(out))

    def test_multi_platform_tool_keeps_healthy_peer(self):
        from media_watch.server import make_server

        async def check():
            app=make_server(self.store,self.cfg)
            def sample(store,cfg,platform,*args):
                if platform=="xhs":
                    raise KeyError("private exception detail")
                return {"status":"ok","posts_observed":1}
            with patch.object(collect,"live_search",side_effect=sample):
                _,result=await app.call_tool("live_search_many",{"platforms":["wb","xhs"],"query":"ferry"})
            self.assertEqual(result["status"],"partial")
            self.assertEqual(result["results"]["wb"]["posts_observed"],1)
            self.assertEqual(result["results"]["xhs"]["reason"],"adapter_error")
            self.assertNotIn("private exception detail",dump(result))
        anyio.run(check)

    def test_bili_malformed_job_does_not_block_next_job(self):
        bad=bili_jobs.enqueue_search(self.store,self.cfg,[{"query":"broken","page":1,"latest":False}])["job_id"]
        good=bili_jobs.enqueue_search(self.store,self.cfg,[{"query":"valid","page":1,"latest":False}])["job_id"]
        with self.store.connect(write=True) as db:
            db.execute("UPDATE bili_evidence_jobs SET work=json_set(work,'$.items',json('[]')) WHERE id=?",(bad,))
        with patch.object(bili_jobs,"live_search",return_value={"status":"ok","posts_observed":1,
                                                                "items":[{"item_ref":"a"*64,"title":None}]}):
            bili_jobs.step(self.store,self.cfg)
            bili_jobs.step(self.store,self.cfg)
        self.assertEqual(bili_jobs.status(self.store,bad)["status"],"failed")
        self.assertEqual(bili_jobs.status(self.store,good)["status"],"ok")

    def test_monitor_rolls_window_over_downtime_and_reports_attempt(self):
        plan=research.Plan(question="recent ferry",max_age_days=1,platforms=["wb"],
                           angles=[research.Angle(name="open",queries=["ferry"])])
        original=time.time()-86400*30
        with patch.object(research.time,"time",return_value=original):
            ident=research.monitor(self.store,self.cfg,plan=plan)["monitor_id"]
        current=time.time()
        research._cycles(self.store,current)
        with self.store.connect() as db:
            data=json.loads(db.execute("SELECT plan FROM research_jobs WHERE monitor=?",(ident,)).fetchone()[0])
        self.assertAlmostEqual(relevance.timestamp(data["after"]),current-86400,places=4)
        self.assertIsNone(research.monitors(self.store)[0]["last_attempt_at"])
        research._claim(self.store,current)
        result=research.monitors(self.store)[0]
        self.assertEqual(result["last_attempt_at"],current)
        self.assertIsNone(result["last_run_at"])
        status=research.status(self.store,result["active_job_id"])
        self.assertIsNone(status["next_at_epoch"])
        self.assertEqual(status["lease_recovery_at_epoch"],current+research.LEASE_SECONDS)
        self.assertTrue(status["has_pending_work"])

    def test_queue_age_does_not_consume_evidence_window(self):
        plan=research.Plan(question="ferry",platforms=["wb"],max_job_hours=1,max_discovery=1,max_details=0,
                           angles=[research.Angle(name="ferry",queries=["ferry"])])
        ident=research.start(self.store,self.cfg,plan)["job_id"]
        with self.store.connect(write=True) as db:
            db.execute("UPDATE research_jobs SET created=0")
        with patch.object(research,"_cached_execute",return_value={"status":"ok","posts_observed":0}):
            research.step(self.store,self.cfg)
        out=research.status(self.store,ident)
        self.assertEqual(out["status"],"finished")
        self.assertGreater(out["started_at_epoch"],0)

    def test_old_database_migrates_and_initialized_open_does_not_take_writer_lock(self):
        old=self.root/"old.sqlite3"
        with closing(sqlite3.connect(old)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA_V1)
            db.execute("INSERT INTO meta VALUES ('cursor_key',?)",("12"*32,))
        migrated=Store(old)
        writer=sqlite3.connect(old)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        started=time.monotonic()
        reopened=Store(old)
        self.assertLess(time.monotonic()-started,1)
        self.assertEqual(reopened.key,migrated.key)
        self.assertEqual(reopened.key,bytes.fromhex("12"*32))
        with reopened.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],len(MIGRATIONS))

    def test_prune_preserves_cited_snapshot_and_flags_cursor_history(self):
        def save(name,body):
            return self.store.ingest(Batch.model_validate({"source":"news","items":[{
                "id":name,"title":body,"url":"https://example.net/"+name}]}),candidate_limit=1)["candidates"][0]
        first=save("pt","ferry old")
        watch=self.store.create_watch("news",None,"ferry",["body"])["watch_id"]
        deleted=save("pt","ferry update")
        latest=save("pt","ferry new")
        current=self.store.updates(watch,None,1)["next_cursor"]
        plan=research.Plan(question="ferry",angles=[research.Angle(name="ferry",queries=["ferry"])])
        job=research.start(self.store,None,plan)["job_id"]
        with self.store.connect(write=True) as db:
            db.execute("UPDATE revisions SET observed_at='2020-01-01T00:00:00+00:00'")
            db.execute("UPDATE events SET observed_at='2020-01-01T00:00:00+00:00'")
            research._add(db,job,plan.model_dump(),"ferry",[first],"ferry")
        self.assertGreater(maintenance.prune(self.store)["counts"]["watch_events"],0)
        self.assertEqual(self.store.item(deleted["item_ref"],deleted["snapshot_ref"])["status"],"ok")
        maintenance.prune(self.store,apply=True)
        self.assertEqual(self.store.item(first["item_ref"],first["snapshot_ref"])["status"],"ok")
        self.assertEqual(self.store.item(latest["item_ref"],latest["snapshot_ref"])["status"],"ok")
        self.assertEqual(self.store.item(deleted["item_ref"],deleted["snapshot_ref"])["status"],"snapshot_unavailable")
        self.assertTrue(self.store.updates(watch,current,5)["history_truncated"])


class Quality(TestCase):
    def test_bad_ids_are_counted_without_losing_valid_posts_or_comments(self):
        rows=[{"note_id":"1","title":"first"},{"title":"no id"},{"title":"another no id"},
              {"note_id":"2","title":"second"},{"note_id":"1","title":"duplicate"}]
        comments=[{"note_id":"1","comment_id":"c1","content":"valid reply"},{"note_id":"2","content":"no id"}]
        batch,skips,n=collect._normalize_sample("xhs",rows,comments)
        self.assertEqual([i.id for i in batch.items],["1","2"])
        self.assertEqual(n,1)
        self.assertEqual(skips,{"post_without_stable_id":2,"duplicate_post_id":1,"comment_without_stable_id_or_content":1})
        batch,_,_=collect._normalize_sample("bili",[{"bvid":"BV1"},{"bvid":"BV2"}])
        self.assertEqual([i.id for i in batch.items],["BV1","BV2"])

    def test_promotion_heavy_partial_sample_and_evidence_gap(self):
        with TemporaryDirectory() as temp:
            store=Store(Path(temp)/"db.sqlite3")
            cfg=collect.Config(checkout=temp,python=sys.executable,live_search_platforms=["xhs"])
            plan=research.Plan(question="广州租房押金能否退",max_discovery=2,max_details=0,platforms=["xhs"],
                angles=[research.Angle(name="广州租房",queries=["广州租房"],evidence_terms=["收据"])])
            job=research.start(store,cfg,plan)["job_id"]
            rows=[{"note_id":str(i),"title":f"广州租房 限时优惠 私信领取福利 {i}","desc":f"私信领取优惠券 加微信 {i}",
                   "creator_hash":f"promo{i}"} for i in range(1,17)]
            heading="广州租房押金退还记录和个人办理流程分享与关键细节说明"
            note="广州租房押金：我亲测去现场找房东，交接后核对明细，逐项确认每笔款项和原始支付时间。"
            rows.extend([
                {"note_id":"17","title":heading,"desc":note,"creator_hash":"one"},
                {"note_id":"18","title":heading,"desc":"广州租房押金：我去现场找房东，先拍下水电表读数。","creator_hash":"two"},
                {"note_id":"19","title":heading,"desc":note,"creator_hash":"three"},
                {"note_id":"20","title":"广州租房办理指南","desc":"广州租房经验：周末坐地铁去看房，楼下有菜场。","creator_hash":"four"},
            ])
            calls=[]
            def sample(store,cfg,platform,query,*args,**kwargs):
                calls.append(query)
                data=rows if len(calls)==1 else [
                    {"note_id":"21","title":"广州租房实测","desc":"广州租房：我退租拿到原押金收据，退回3000元。","creator_hash":"five"}]
                batch,_,_=collect._normalize_sample("xhs",data)
                indexed=store.ingest(batch,candidate_limit=20)
                return {"status":"partial","posts_observed":len(data),"items":indexed["candidates"]}
            with patch.object(collect,"live_search",side_effect=sample):
                research.step(store,cfg)
                before=research.status(store,job,20)
                self.assertEqual(before["candidate_count"],20)
                self.assertEqual(before["quality_counts"]["promo_likely"],16)
                self.assertEqual(before["evidence_review"][0]["posts_with_passage"],0)
                self.assertEqual(before["tasks"][-1]["spec"]["adaptive"],"evidence_gap")
                same_heading=[p for p in before["selected"] if p["title"]==heading]
                self.assertEqual(len(same_heading),2)
                self.assertEqual(same_heading[0]["shared_title_with"],[same_heading[1]["item_ref"]])
                self.assertEqual(sum(len(p["possible_copies"]) for p in before["selected"]),1)
                research.step(store,cfg)
            final=research.status(store,job,20)
            self.assertEqual(calls,["广州租房","广州租房 收据"])
            self.assertEqual(final["evidence_review"][0]["posts_with_passage"],1)
