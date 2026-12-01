import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from media_watch.collect import Config, Deadlines, Target, _run, collect, live_search
from media_watch.models import Batch
from media_watch import research
from media_watch.relevance import assess, classify, objective, shortlist
from media_watch.store import Store, search_tokens


class Improvements(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.store=Store(self.root/"test.sqlite3")
        posts=[]
        for i,text in enumerate(["AI agent 的威胁情报和检测", "AI agent 威胁快速检测", "攻防 Agent 实例", "独立攻击研究"]):
            posts.append({"id":str(i),"title":text,"url":f"https://example.org/{i}",
                          "sections":{"body":[{"id":"body","origin":"source","text":text}]},
                          "coverage":{"body":{"state":"sampled"}}})
        self.store.ingest(Batch.model_validate({"source":"demo","items":posts}))

    def query(self,text,**kwargs):
        return self.store.search(text,[],["body"],None,kwargs.pop("limit",10),kwargs.pop("cursor",None),**kwargs)

    def test_phrase_tokens_and_auto(self):
        self.assertEqual(search_tokens("AI agent 威胁检测"),["ai","agent","威胁","胁检","检测"])
        self.assertEqual(self.query("AI agent 威胁检测",match="phrase")["items"],[])
        result=self.query("AI agent 威胁检测")
        # Relaxed Chinese-run matching is explicitly marked, not claimed as exact relevance.
        self.assertEqual(result["match_mode"],"loose_tokens_fallback")
        self.assertTrue(result["match_warning"])
        self.assertEqual({row["native_id"] for row in result["items"]},{"0","1"})
        result=self.query("AI agent 威胁 检测")
        self.assertEqual(result["match_mode"],"tokens_fallback")
        self.assertEqual(len(result["items"]),2)
        self.assertTrue(result["items"][0]["matches"][0]["terms_matched"])
        self.assertEqual(len(self.query("攻防 Agent",match="tokens")["items"]),1)

    def test_alternatives_are_or_and_exclusions_are_exact(self):
        result=self.query("不可能",match="tokens",alternatives=["AI agent 威胁 检测"],exclude=["快速"])
        self.assertEqual(len(result["items"]),1)
        self.assertEqual(result["items"][0]["native_id"],"0")
        self.assertEqual(len(self.query("威胁检测",match="phrase",alternatives=["攻击"])["items"]),1)

    def test_token_cursor_remains_consistent(self):
        first=self.query("AI agent 威胁 检测",limit=1)
        second=self.query("AI agent 威胁 检测",limit=1,cursor=first["next_cursor"])
        self.assertEqual(first["match_mode"],"tokens_fallback")
        self.assertEqual(second["match_mode"],"tokens_fallback")
        self.assertNotEqual(first["items"][0]["item_ref"],second["items"][0]["item_ref"])

    def test_loose_fallback_cursor(self):
        first=self.query("AI agent 威胁检测",limit=1)
        second=self.query("AI agent 威胁检测",limit=1,cursor=first["next_cursor"])
        self.assertEqual(second["match_mode"],"loose_tokens_fallback")
        self.assertNotEqual(first["items"][0]["item_ref"],second["items"][0]["item_ref"])

    def test_content_kind_and_quality_are_explainable(self):
        self.assertEqual(classify("Qwen3+Dify 快速构建合同审查助手")[0],"tutorial")
        self.assertEqual(classify("研究发现 OpenClaw 存在 521 处安全弱点")[0],"incident")
        candidate={"title":"大模型攻防事件","body_preview":"披露 AI agent 入侵"}
        quality=assess(candidate,["AI agent"],"入侵")
        signals=objective(candidate,["AI agent"],"入侵",quality)
        self.assertTrue(signals["title_hit"] or signals["body_hit_count"])
        self.assertIsNone(signals["engagement"])
        self.assertIsNone(signals["author_history"])
        self.assertTrue(signals["not_evidence"])
        self.assertNotIn("relevance",signals)

    def test_marketing_does_not_outrank_incident_on_same_query(self):
        rows=[]
        for ref,title in [("m","AI agent 训练营领取全套资料"),("i","AI agent 入侵事件通报")]:
            row={"item_ref":ref,"source":ref,"title":title,"body_preview":title,"author_id":ref,
                 "url":f"https://example.org/{ref}","facets":["agent"]}
            row["quality"]=assess(row,["AI agent"],"agent")
            rows.append(row)
        self.assertEqual(shortlist(rows,include_low=True)[0]["item_ref"],"i")

    def test_time_filter_does_not_claim_unsupported_sort(self):
        cfg=Config(checkout=str(self.root),python=sys.executable,live_search_platforms=["zhihu","dy"])
        result=live_search(self.store,cfg,"zhihu","提示注入",5,True,None)
        self.assertEqual(result["status"],"unsupported_filter")
        self.assertEqual(result["sorted_by"],"platform_default")
        self.assertIn("time_order_unsupported",result["not_covered"])
        self.assertEqual(result["fresh_window"],{"publish_days":None})

    def test_export_probe_records_failure_without_raw_payload(self):
        (self.root/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
        (self.root/"main.py").write_text('''import sys
from pathlib import Path
p=Path(sys.argv[sys.argv.index("--save_data_path")+1])/"tieba"/"jsonl"
p.mkdir(parents=True)
(p/"search_contents_test.jsonl").write_text("{not json}")
''')
        package=self.root/"media_platform"/"tieba"
        package.mkdir(parents=True)
        (package/"client.py").write_text("class BaiduTieBaClient:\n async def get_notes_by_keyword(self): pass\n")
        cfg=Config(checkout=str(self.root),python=sys.executable,require_saved_login=False,
                   targets={"x":Target(platform="tieba",mode="search",selector="测试")})
        result=collect(self.store,cfg,"x")
        self.assertEqual(result["reason"],"export_not_imported",result)
        self.assertEqual(result["export_error_type"],"JSONDecodeError")
        self.assertEqual(result["export_probe"]["found"],["tieba/jsonl/search_contents_test.jsonl"])
        self.assertEqual(result["export_probe"]["expected"],"tieba/jsonl/search_contents_*.jsonl")
        self.assertNotIn("not json",json.dumps(result))

    def test_deadline_validation(self):
        cfg=Config(checkout=str(self.root),python=sys.executable,live_search_platforms=["bili"],
                   deadline=Deadlines(search=5,detail=300,comments=600))
        self.assertEqual(cfg.deadline.detail,300)

    def test_timeout_keeps_already_exported_posts(self):
        (self.root/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
        (self.root/"main.py").write_text('''import json,sys,time
from pathlib import Path
p=Path(sys.argv[sys.argv.index("--save_data_path")+1])/"bili"/"jsonl"
p.mkdir(parents=True)
(p/"detail_contents_test.jsonl").write_text(json.dumps({"video_id":"12","title":"已保存"})+"\\n")
time.sleep(10)
''')
        cfg=Config(checkout=str(self.root),python=sys.executable,require_saved_login=False,
                   live_search_platforms=["bili"],deadline=Deadlines(detail=5))
        target=Target(platform="bili",mode="detail",selector="12")
        result=_run(self.store,cfg,None,target,"mediacrawler-bili",candidate_limit=0,bili_send_gap=0)
        self.assertEqual(result["status"],"timeout",result)
        self.assertEqual(result["phase"],"detail")
        self.assertEqual(result["partial_export_probe"]["posts"],1)
        self.assertEqual(result["posts_observed"],1)

    def test_age_window_does_not_exclude_unknown_publication(self):
        plan=research.Plan(question="研究",angles=[research.Angle(name="风险",queries=["威胁"])],max_age_days=7)
        data=research._plan(None,plan)
        self.assertIsNotNone(data["after"])
        quality=assess({"title":"威胁","published_at":None},["威胁"],"风险",
                       after=research.relevance.timestamp(data["after"]))
        self.assertEqual(quality["time_scope"],"unknown")


if __name__=="__main__":
    unittest.main()
