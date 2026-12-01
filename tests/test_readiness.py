import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from media_watch import capabilities, onboarding, research
from media_watch.collect import Config
from media_watch.store import Store

ROOT=Path(__file__).resolve().parents[1]
PLAN={"question":"coffee grinder experiences","angles":[{"name":"experience","queries":["coffee grinder"]}],
      "max_details":0,"comments":0}


class Readiness(unittest.TestCase):
    def test_mcp_auto_routes_api_only_research_and_preserves_index_only(self):
        import anyio
        from media_watch.server import make_server
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"MEDIA_WATCH_YOUTUBE_API_KEY":"test-secret"},clear=True), \
             patch("media_watch.youtube.build_opener") as opener:
            store=Store(Path(tmp)/"index")
            opener.return_value.open.return_value=io.BytesIO(json.dumps({"items":[
                {"id":{"videoId":"abcde123456"},"snippet":{"title":"Coffee grinder review",
                 "description":"Coffee grinder experiences after a year"}}]}).encode())

            async def start(**kwargs):
                result=await make_server(store).call_tool("start_research",{"plan":{**PLAN,**kwargs}})
                return result[1]

            index=anyio.run(start)
            self.assertTrue(index["index_only"])
            explicit=anyio.run(lambda: start(use_configured_sources=True,api_search_sources=[]))
            self.assertTrue(explicit["index_only"])
            self.assertEqual(explicit["live_source_gap"],"no_configured_search_source")
            research.step(store,None)
            opener.assert_not_called()
            live=anyio.run(lambda: start(use_configured_sources=True))
            self.assertEqual(live["selected_sources"],{"platforms":[],"api_search_sources":["youtube"],
                                                       "reddit_communities":[]})
            research.step(store,None)
            opener.return_value.open.assert_called_once()
            found=store.search("coffee grinder",["youtube-search"],["body"],None,10,None)
            self.assertEqual(found["items"][0]["native_id"],"abcde123456")

    def test_inventory_separates_profile_guard_credentials_and_transport(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{"MEDIA_WATCH_YOUTUBE_API_KEY":"test-secret"},clear=True), \
             patch("media_watch.youtube.build_opener") as opener:
            root=Path(tmp)
            (root/"main.py").touch()
            store=Store(root/"index")
            cfg=Config(checkout=tmp,python=sys.executable,live_search_platforms=["xhs"],detail_platforms=["xhs"])
            state=capabilities.inventory(store,cfg,read_only=True)
            self.assertEqual(state["collectors"]["xhs"]["status"],"login_required")
            self.assertFalse(state["collectors"]["xhs"]["capabilities"]["thread_monitor"])
            self.assertEqual(state["official_apis"]["youtube"]["status"],"eligible_unverified")
            self.assertEqual(state["official_apis"]["reddit"]["status"],"not_configured")
            self.assertEqual(state["browser_observations"]["status"],"import_requires_writable_mcp")
            self.assertNotIn("test-secret",str(state))
            with store.connect(write=True) as db:
                db.execute("CREATE TABLE youtube_control(id INTEGER PRIMARY KEY, paused INTEGER)")
                db.execute("INSERT INTO youtube_control VALUES(1,1)")
            self.assertEqual(capabilities.inventory(store)["official_apis"]["youtube"]["status"],"paused")
            opener.assert_not_called()

    def test_probe_distinguishes_authorized_empty_lookup_and_indexed_sample(self):
        with TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"index")
            with patch("media_watch.amap.search",return_value={"status":"ok","items":[]}):
                state=onboarding.healthcheck(store,None,"amap","咖啡")
                self.assertTrue(state["provider_request_succeeded"])
                self.assertFalse(state["live_verified"])
            with patch("media_watch.reddit_search.search",return_value={"status":"ok","candidates":[{"item_ref":"a"}]}):
                state=onboarding.healthcheck(store,None,"reddit","coffee")
                self.assertTrue(state["live_verified"])
                self.assertEqual(state["scope"],"one_live_ingestion_probe")

    def test_generated_stdio_config_preserves_working_directory_independent_paths(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)/"with spaces"
            env=dict(os.environ,PYTHONPATH=str(ROOT))
            def cli(*args):
                return json.loads(subprocess.check_output(
                    [sys.executable,"-m","media_watch","--home",str(root),*args],
                    cwd=tmp,env=env,encoding="utf-8",timeout=20))
            cli("init","--index-only")
            config=root/"external.json"
            config.write_text('{"reddit_communities":["Python"]}',encoding="utf-8")
            result=cli("mcp-config","--collector-config",str(config))
            entry=result["mcpServers"]["media-watch"]
            self.assertTrue(Path(entry["command"]).is_absolute())
            self.assertEqual(entry["args"],["-E","-m","media_watch","--home",str(root.resolve()),"--db",
                             str(root.resolve()/"index.sqlite3"),"serve","--collector-config",str(config.resolve())])
            hermes=cli("mcp-config","--client","hermes","--collector-config",str(config))
            self.assertEqual(hermes["mcp_servers"]["media_watch"],{**entry,"timeout":160})
            self.assertEqual(cli("demo")["changed"],1)
            self.assertEqual(cli("demo")["unchanged"],1)
            found,=cli("query","咖啡","--source","media-watch-demo")["items"]
            self.assertIn("虚构演示",found["title"])
