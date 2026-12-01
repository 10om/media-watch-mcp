from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import anyio

from media_watch import discovery, open_sources, tags
from media_watch.__main__ import PollerConfig, poll_once
from media_watch.server import make_server
from media_watch.store import Store


class OpenSourcesTest(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name)
        self.store=Store(self.base/"db")

    def test_web_tool_imports_page_quotes_and_searches_without_fetching(self):
        async def check():
            async def call(app,tool,**args):
                _,data=await app.call_tool(tool,args)
                return data
            app=make_server(self.store)
            report=await call(app,"import_web_observations",origin="web-reader",query="转写",
                observations=[{"url":"https://example.org/file.pdf?token=private","title":"Guide",
                               "excerpt":"保留本地原文，支持离线转写。","kind":"document","page":4}])
            self.assertFalse(report["live_fetch_performed"])
            found=(await call(app,"search",query="离线转写",sources=["open-web"]))["items"][0]
            self.assertEqual(found["url"],"https://example.org/file.pdf#page=4")
            cited=await call(app,"get_evidence",item_ref=found["item_ref"],section="body")
            self.assertEqual(cited["items"][0]["text"],"保留本地原文，支持离线转写。")
            self.assertEqual(cited["status"],"partial")
            denied=await call(app,"import_web_observations",origin="operator",
                              observations=[{"url":"https://agency.gov.cn/page","title":"out of scope","excerpt":"skip"}])
            self.assertEqual(denied["status"],"invalid")
            route=await call(app,"get_source_routes",task="search")
            self.assertIn("import_web_observations",route["routes"]["search"]["tools"])
        with patch("media_watch.open_sources.build_opener") as network:
            anyio.run(check)
            network.assert_not_called()

    def test_release_poll_persists_revisions_and_stops_globally_on_denial(self):
        def target(repo,source):
            return {"repository":repo,"source":source,"kind":"github-releases","allow_non_social":True,"interval_seconds":3600}
        a,b=PollerConfig.model_validate({"targets":[target("org/repo","github-first"),target("org/second","github-second")]}).targets
        body={"id":42,"name":"Tool v1.0","html_url":"https://github.com/org/repo/releases/tag/v1.0",
              "body":"First release notes","published_at":"2026-12-01T00:00:00Z","author":{"login":"maintainer"}}
        def response(row):
            return io.BytesIO(json.dumps([row]).encode())
        with patch("media_watch.open_sources.build_opener") as network, patch("media_watch.open_sources.time.time") as clock:
            read=network.return_value.open
            clock.return_value=10000
            read.side_effect=[response(body),response({**body,"body":"Corrected release notes"}),
                              HTTPError("url",429,"limited",{},None)]
            self.assertEqual(poll_once(self.store,a,self.base)["changed"],1)
            watch=self.store.create_watch(a.source,None,None,["body"],all_items=True)
            self.assertEqual(poll_once(Store(self.store.path),a,self.base)["status"],"cooldown")
            clock.return_value+=3601
            self.assertEqual(poll_once(self.store,a,self.base)["changed"],1)
            events=self.store.updates(watch["watch_id"],None,10)["items"]
            self.assertEqual(len(events),1)
            self.assertEqual(poll_once(self.store,b,self.base)["status"],"paused")
            self.assertEqual(poll_once(Store(self.store.path),a,self.base)["status"],"paused")
            self.assertEqual(read.call_count,3)
            self.assertIn("/repos/org/repo/releases?",read.call_args_list[0].args[0].full_url)

    def test_discovery_deduplicates_reposts_and_keeps_observation_date_distinct(self):
        def observe(host,n,text,age,label="tool",ad=False,publish=None):
            model=open_sources.Observation(url=f"https://{host}/post/{n}",title=text,excerpt=text,published_at=publish)
            item=open_sources.import_observations(self.store,[model],"operator")["candidates"][0]
            ref=item["item_ref"]
            with self.store.connect(write=True) as db:
                db.execute("UPDATE revisions SET observed_at=? WHERE ref=?",
                           ((datetime.now(timezone.utc)-timedelta(hours=age)).isoformat(timespec="seconds"),ref))
            row=next(x for x in tags.list_untagged(self.store,"topics-v1","example")["items"] if x["item_ref"]==ref)
            tag=tags.Assessment(item_ref=ref,content_hash=row["content_hash"],relevance="high",value="high",
                                story_cluster=label,is_ad=ad)
            tags.put_tags(self.store,"topics-v1","example",[tag])
        observe("previous.example",1,"earlier mention",11)
        observe("first.example",2,"first user report",1,publish="2023-03-01T00:00:00Z")
        observe("second.example",3,"second user report",2)
        observe("repost.example",4,"first user report",0)
        observe("seller.example",5,"sponsored link",0,ad=True)
        observe("new.example",6,"needs a human or agent label",0,label=None)
        self.assertEqual(discovery.sample(self.store,"topics-v1",6,10,[])["candidates"],[])
        result=discovery.sample(self.store,"topics-v1",6,10,["open-web"])
        c,=result["candidates"]
        self.assertEqual((c["recent_count"],c["prior_count"],c["distinct_hosts"]),(2,1,2))
        self.assertEqual(result["excluded"],{"matching_url_or_content":1,"tagged_promotion_or_repost":1})
        self.assertEqual(result["unclustered_recent"][0]["host"],"new.example")
        self.assertIn("2023-03-01T00:00:00Z",[x["published_at"] for x in c["examples"]])
