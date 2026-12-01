import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
import unittest

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from media_watch.__main__ import Target, poll_once
from media_watch.feeds import parse_feed
from media_watch.collect import Config
from media_watch.guard import locked_state
from media_watch.mediacrawler import import_export
from media_watch.models import Batch
from media_watch.store import Store
from media_watch import research

ROOT=Path(__file__).resolve().parents[1]
BATCH=ROOT/"examples"/"demo.json"


class Delivery(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db=Path(self.temp.name)/"test.sqlite3"
        self.store=Store(self.db)
        self.fixture=json.loads(BATCH.read_text())

    def cli(self,*args):
        return subprocess.run([sys.executable,"-m","media_watch","--db",str(self.db),*map(str,args)],
                              cwd=ROOT,check=True,capture_output=True,text=True).stdout

    def test_capabilities_match_stdio_tools_and_only_report_credential_presence(self):
        async def exercise():
            params=StdioServerParameters(command=sys.executable,cwd=ROOT,env={
                "MEDIA_WATCH_YOUTUBE_API_KEY":"fixture-key-do-not-report",
            },args=["-E","-m","media_watch","--home",self.temp.name,"--db",str(self.db),"serve"])
            async with stdio_client(params) as (r,w), ClientSession(r,w) as client:
                handshake=await client.initialize()
                names={tool.name for tool in (await client.list_tools()).tools}
                result=await client.call_tool("get_capabilities",{})
                self.assertFalse(result.isError,str(result))
                catalog=result.structuredContent
                self.assertEqual(catalog["version"],handshake.serverInfo.version)
                self.assertEqual(set(catalog["tool_names"]),names)
                self.assertTrue({"start_research","create_creator_monitor","extract_media_audio",
                                 "import_browser_observations","import_web_observations"} <= names)
                self.assertEqual(catalog["available_source_tools"]["x"],["import_browser_observations"])
                self.assertEqual(catalog["readiness"]["official_apis"]["youtube"]["credentials"],"present_unverified")
                self.assertNotIn("fixture-key-do-not-report",json.dumps(result.model_dump(mode="json")))
        anyio.run(exercise)

    def test_api_only_mcp_job_reports_missing_credentials_without_mc_config(self):
        async def exercise():
            environment={k:v for k,v in os.environ.items() if k not in ('PYTHONPATH','MEDIA_WATCH_YOUTUBE_API_KEY')}
            params=StdioServerParameters(command=sys.executable,cwd=ROOT,env=environment,args=['-E','-m','media_watch','--db',str(self.db),'serve'])
            async with stdio_client(params) as (r,w),ClientSession(r,w) as client:
                await client.initialize()
                result=(await client.call_tool('start_research',{'plan':{'question':'coffee','api_search_sources':['youtube'],
                    'max_details':0,'angles':[{'name':'coffee','queries':['coffee'],'evidence_terms':['aroma'],'evidence_sections':['transcript']}]}})).structuredContent
                self.assertEqual(result['status'],'queued')
                with anyio.fail_after(10):
                    while True:
                        view=(await client.call_tool('get_research',{'job_id':result['job_id']})).structuredContent
                        if view['status']!='queued': break
                        await anyio.sleep(.25)
                self.assertEqual(view['status'],'partial')
                self.assertEqual(view['tasks'][0]['result']['reason'],'youtube_api_key_missing')
                self.assertEqual(view['evidence_review'][0]['state'],'insufficient_evidence')
                self.assertEqual(view['evidence_review'][0]['sections'],['transcript'])
                self.assertEqual(view['evidence_review'][0]['followups'],[])
        anyio.run(exercise)

    def test_delete_monitor_over_stdio_retains_index(self):
        self.cli('ingest', BATCH)
        plan=research.Plan(question='coffee',api_search_sources=['youtube'],max_details=0,
                           angles=[research.Angle(name='coffee',queries=['coffee'])])
        monitor=research.monitor(self.store,None,plan=plan)['monitor_id']
        with self.store.connect(write=True) as db:
            db.execute('UPDATE research_monitors SET next_at=? WHERE id=?',(time.time()+3600,monitor))
        async def exercise():
            params=StdioServerParameters(command=sys.executable,cwd=ROOT,args=['-E','-m','media_watch','--db',str(self.db),'serve'])
            async with stdio_client(params) as (r,w),ClientSession(r,w) as client:
                await client.initialize()
                deleted=await client.call_tool('delete_research_monitor',{'monitor_id':monitor})
                self.assertFalse(deleted.isError,str(deleted))
                self.assertEqual(deleted.structuredContent['status'],'deleted')
                self.assertEqual((await client.call_tool('get_monitor_events',{'monitor_id':monitor})).structuredContent['status'],'not_found')
                self.assertTrue((await client.call_tool('search',{'query':'5800','sections':['image_text']})).structuredContent['items'])
        anyio.run(exercise)

    def test_hermes_contract_with_real_stdio_and_no_platform_requests(self):
        root=self.db.parent
        # Any upstream attempt would create this marker before returning.
        (root/"main.py").write_text("from pathlib import Path\nPath('unexpected-network-job').touch()\n")
        config=root/"collector.json"
        config.write_text(Config(checkout=str(root),python=sys.executable,require_saved_login=False,
                          live_search_platforms=["dy","bili","zhihu"],detail_platforms=["bili","xhs"]).model_dump_json())
        sample=[("1","证据","28","2026-09-30T16:00:00Z"),
                ("2","另一篇","286","2026-10-02T00:00:00Z"),
                ("3","第三篇","72828","2026-10-02T00:00:00Z"),
                ("4","证据在标题","203128","2026-09-30T15:59:00Z")]
        posts=[{"id":i,"title":title,"url":"https://example.org/"+i,"published_at":date,
                "sections":{"metrics":[{"id":"likes","text":count,"origin":"source"}],
                            "body":[{"id":"post","text":"证据正文","origin":"source"}]},
                "coverage":{"metrics":{"state":"sampled"},"body":{"state":"sampled"}}} for i,title,count,date in sample]
        self.store.ingest(Batch.model_validate({"source":"mediacrawler-bili","items":posts}))
        async def check():
            params=StdioServerParameters(command=sys.executable,cwd=ROOT,args=[
                "-E","-m","media_watch","--db",str(self.db),"serve","--collector-config",str(config)])
            async with stdio_client(params) as (r,w),ClientSession(r,w) as client:
                from media_watch import __version__
                self.assertEqual((await client.initialize()).serverInfo.version,__version__)
                async def call(name,**kw):
                    reply=await client.call_tool(name,kw)
                    self.assertFalse(reply.isError,str(reply))
                    return reply.structuredContent
                schemas={item.name:item.inputSchema for item in (await client.list_tools()).tools}
                self.assertIn('include_low',schemas['get_research']['properties'])
                self.assertIn('page_token',schemas['search_youtube']['properties'])
                self.assertIn('page_token',schemas['search_reddit_site']['properties'])
                self.assertIn('item_ref',schemas['fetch_youtube_comments']['properties'])
                self.assertIn('query',schemas['search_xhs_with_evidence']['properties'])
                unsupported=await call("live_search",platform="zhihu",query="证据",latest=True)
                self.assertEqual(unsupported["status"],"unsupported_filter")
                self.assertEqual(unsupported["items"],[])
                xhs=await call('collect_known_post',platform='xhs',url='https://www.xiaohongshu.com/explore/abcd1234abcd1234abcd1234')
                self.assertEqual(xhs['reason'],'xhs_direct_note_url_with_access_parameters_required')
                exact=await call("search",query="28",sections=["metrics"],published_after="2026-10-01")
                post,=exact["items"]
                self.assertEqual(post["native_id"],"1")
                self.assertEqual((await call("search",query="证据",sections=["title"],published_before="2026-10-01"))["items"][0]["native_id"],"4")
                rank=await call("search",query="证据",sort="relevance",limit=1)
                self.assertEqual(rank["items"][0]["native_id"],"1")
                second=await call("search",query="证据",sort="relevance",limit=1,cursor=rank["next_cursor"])
                self.assertEqual(second["items"][0]["native_id"],"4")
                first=await call("search",query="证据",sort="oldest",limit=1)
                self.assertEqual(first["items"][0]["native_id"],"1")
                title=await call("get_evidence",item_ref=post["item_ref"],section="title",evidence_id="title")
                self.assertEqual(title["items"][0]["text"],"证据")
                self.assertEqual(title["status"],"ok")
                body=await call("get_evidence",item_ref=post["item_ref"],section="body")
                self.assertEqual(body["status"],"partial")
                self.assertTrue(body["reason"])
                watch=(await call("put_watch",source="mediacrawler-bili",keyword="证据",sections=["title"]))["watch_id"]
                self.store.ingest(Batch.model_validate({"source":"mediacrawler-bili","items":[
                    {**posts[0],"id":"new","url":"https://example.org/new"}]}))
                self.assertTrue((await call("get_updates",watch_id=watch))["items"])
                self.assertEqual((await call("delete_watch",watch_id=watch))["status"],"deleted")
                self.assertEqual((await call("get_updates",watch_id=watch))["status"],"not_found")
                self.assertTrue((await call("search",query="证据",sections=["title"]))["items"])
                plan={"question":"证据","angles":[{"name":"证据","queries":["证据"]}],"platforms":[]}
                scheduled=await call("start_research",plan=plan)
                self.assertTrue(scheduled["index_only"])
                with anyio.fail_after(10):
                    while True:
                        job=await call("get_research",job_id=scheduled["job_id"])
                        if job["status"]!="queued":
                            break
                        await anyio.sleep(.25)
                self.assertEqual(job["tasks"],[])
                self.assertTrue(job["selected"])
                self.assertTrue((await call("get_research",job_id=scheduled["job_id"],include_low=True))["include_low"])
                self.assertEqual((await call("get_collection_history"))["runs"],[])
                with locked_state(str(root)) as (state,save):
                    for p in ("dy","bili"):
                        state.attempts[p]=[time.time()]
                    save()
                blocked=await call("live_search_many",platforms=["dy","bili"],query="证据")
                self.assertEqual(blocked["status"],"rate_limited")
                self.assertEqual(blocked["platform_status_counts"],{"rate_limited":2})
                self.assertGreater(blocked["retry_after_seconds"],0)
        anyio.run(check)
        self.assertFalse((root/"unexpected-network-job").exists())

    def test_sdk_evidence_watch_and_withdrawal(self):
        self.cli("ingest",BATCH)
        async def e2e():
            p=StdioServerParameters(command=sys.executable,args=["-m","media_watch","--db",str(self.db),"serve"],
                                    env=dict(os.environ),cwd=ROOT)
            async with stdio_client(p) as (r,w), ClientSession(r,w) as client:
                await client.initialize()
                api={t.name for t in (await client.list_tools()).tools}
                self.assertIn("get_evidence",api)

                async def tool(name, **args):
                    result=await client.call_tool(name,args)
                    self.assertFalse(result.isError,str(result))
                    return result.structuredContent

                result=await tool("search",query="5800",sources=["demo"],sections=["image_text"])
                [post]=result["items"]
                ref=post["item_ref"]
                snap=post["snapshot_ref"]
                self.assertEqual(post["matches"][0]["image_number"],1)
                detail=await tool("get_item",item_ref=ref)
                self.assertEqual(detail["coverage"]["transcript"]["state"],"pending")
                self.assertEqual(detail["coverage"]["comments"]["platform_reported_count"],300)
                self.assertEqual(detail["coverage"]["comments"]["deliverable_count"],2)
                page=await tool("get_evidence",item_ref=ref,section="body",limit=1)
                first=page["next_cursor"]
                watch=await tool("put_watch",source="demo",author_id="housing-channel",
                                 keyword="5500",sections=["transcript"])
                self.assertFalse((await tool("get_updates",watch_id=watch["watch_id"]))["items"])
                self.cli("attach-captions","demo","apartment-1","video-1",ROOT/"examples"/"demo.vtt")
                self.cli("attach-captions","demo","apartment-1","video-1",ROOT/"examples"/"demo.vtt")
                repeat=json.loads(self.cli("ingest",BATCH))
                self.assertEqual(repeat["unchanged"],1)
                update=await tool("get_updates",watch_id=watch["watch_id"])
                self.assertEqual([x["kind"] for x in update["items"]],["first_match"])
                self.assertFalse((await tool("get_updates",watch_id=watch["watch_id"],cursor=update["next_cursor"]))["items"])
                new=await tool("search",query="5500",sections=["transcript"])
                self.assertEqual(new["items"][0]["matches"][0]["start_ms"],42000)
                self.assertNotEqual(new["items"][0]["snapshot_ref"],snap)
                page2=await tool("get_evidence",item_ref=ref,section="body",limit=1,cursor=first)
                self.assertEqual(page2["snapshot_ref"],snap)
                self.assertEqual(page2["items"][0]["id"],"p2")
                self.assertIsNone(page2["next_cursor"])
                c=await tool("get_evidence",item_ref=ref,section="comments")
                self.assertEqual(c["status"],"partial")
                self.assertEqual(c["items"][1]["parent_id"],"c1")
                self.assertTrue(c["items"][1]["is_creator"])
                bad=await client.call_tool("get_evidence",{"item_ref":ref,"section":"comments","cursor":first})
                self.assertTrue(bad.isError)
                self.store.ingest(Batch(source="demo",items=[],withdrawn_ids=["apartment-1"]))
                removed=await tool("get_evidence",item_ref=ref,section="body",limit=1,cursor=first)
                self.assertEqual(removed["status"],"withdrawn")
                self.assertEqual((await tool("get_updates",watch_id=watch["watch_id"],cursor=update["next_cursor"]))["items"][0]["kind"],"withdrawn")
                self.assertEqual((await tool("search",query="5500"))["items"],[])
        anyio.run(e2e)

    def test_poller_failure_is_not_no_update_and_author_rename_does_not_break(self):
        path=Path(self.temp.name)/"feed.json"
        path.write_text(BATCH.read_text())
        target=Target(source="demo",kind="json",file=path.name)
        self.assertEqual(poll_once(self.store,target,path.parent)["changed"],1)
        watch=self.store.create_watch("demo","housing-channel",None,["body"])["watch_id"]
        path.unlink()
        self.assertEqual(poll_once(self.store,target,path.parent)["status"],"failed")
        self.assertEqual(self.store.updates(watch,None,5)["status"],"partial")
        update=copy.deepcopy(self.fixture)
        update["items"][0].update(id="new-1",author_name="改名后的博主")
        path.write_text(json.dumps(update))
        self.assertEqual(poll_once(self.store,target,path.parent)["changed"],1)
        self.assertEqual(poll_once(self.store,target,path.parent)["unchanged"],1)
        event,=self.store.updates(watch,None,5)["items"]
        self.assertEqual(event["kind"],"new_post")
        self.assertEqual(event["author_name"],"改名后的博主")

    def test_stopped_poller_cannot_claim_no_updates(self):
        self.store.ingest(Batch.model_validate(self.fixture))
        self.store.register_schedule("demo",60)
        watch=self.store.create_watch("demo","housing-channel",None,["body"])["watch_id"]
        with self.store.connect(write=True) as db:
            db.execute("UPDATE sources SET last_success=? WHERE source='demo'",("2020-01-01T00:00:00+00:00",))
        result=self.store.updates(watch,None,5)
        self.assertEqual(result["status"],"partial")
        self.assertEqual(result["coverage"][0]["status"],"stale")
        self.assertFalse(result["items"])

    def test_feed_adapter_author_and_omitted_media(self):
        xml=b"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
          <entry><yt:videoId>123</yt:videoId><yt:channelId>UC-demo</yt:channelId>
          <title>New video</title><link href="https://example.org/video/123"/>
          <author><name>Channel</name></author><summary type="html">&lt;p&gt;Summary&lt;/p&gt;</summary>
          </entry></feed>"""
        self.store.ingest(parse_feed("youtube-demo",xml))
        result=self.store.search("summary",[],["body"],"UC-demo",10,None)
        item,=result["items"]
        detail=self.store.item(item["item_ref"],None)
        self.assertEqual(detail["coverage"]["body"]["state"],"sampled")
        self.assertEqual(detail["coverage"]["transcript"]["state"],"unknown")
        with self.assertRaises(ValueError):
            parse_feed("demo",b'<!DOCTYPE rss [<!ENTITY x "xx">]><rss/>')

    def test_feed_retains_media_references_without_fetching_or_credentials(self):
        xml=b'''<rss xmlns:media="http://search.yahoo.com/mrss/"><channel><item>
          <guid>one</guid><title>Post</title><link>https://example.org/posts/one</link>
          <description><![CDATA[<p>Hello</p><img src="/cover.jpg?token=secret"><img src="/cover.jpg?token=other"><img src="https://user:pass@example.org/private">]]></description>
          <enclosure url="https://cdn.example.org/talk.mp3?sig=secret" type="audio/mpeg"/>
          <media:content url="https://cdn.example.org/film.mp4" type="video/mp4"/>
          </item></channel></rss>'''
        result=self.store.ingest(parse_feed("rss-demo",xml))
        self.assertEqual(result["status"],"ok")
        item=self.store.search("Hello",["rss-demo"],["body"],None,10,None)["items"][0]
        from media_watch.media import manifest
        assets=manifest(self.store,item["item_ref"])["assets"]
        self.assertEqual({(x["kind"],x["url"]) for x in assets},{
            ("image","https://example.org/cover.jpg"),
            ("audio","https://cdn.example.org/talk.mp3"),
            ("video","https://cdn.example.org/film.mp4")})
        self.assertTrue(all(x["state"]=="reference_only" for x in assets))
        self.assertEqual(manifest(self.store,item["item_ref"])["coverage"]["attachments"]["state"],"sampled")

    def test_empty_sections_repeat_and_search_cursor_snapshot(self):
        self.store.ingest(Batch.model_validate(self.fixture))
        sample=[{"id":"second","title":"电费","url":"https://example.org/second","sections":{"body":[]},
                 "coverage":{"body":{"state":"complete"}}}]
        b=Batch.model_validate({"source":"demo","items":sample})
        self.assertEqual(self.store.ingest(b)["changed"],1)
        self.assertEqual(self.store.ingest(b)["unchanged"],1)
        result=self.store.search("电费",[],["body"],None,1,None)
        self.assertEqual(len(result["items"]),1)
        again=self.store.search("电费",[],["body"],None,1,result["next_cursor"])
        self.assertEqual(again["items"][0]["title"],"周末看房")

    def test_mediacrawler_import_does_not_claim_comments_or_media_complete(self):
        batch=import_export("xhs",[{"note_id":"n1","title":"sample","desc":"原文", "creator_hash":"raw-account",
                             "comment_count":"300", "time":1760000000000,
                             "image_list":["https://example.org/a.png?token=private"]}],
                             [{"note_id":"n1","comment_id":"c1","content":"comment"}])
        [item]=batch.items
        self.assertEqual(item.coverage["comments"].state,"sampled")
        self.assertEqual(item.coverage["comments"].platform_reported_count,300)
        self.assertNotIn("transcript",item.coverage)
        self.assertNotIn("raw-account",item.model_dump_json())
        self.assertNotIn("token=",item.model_dump_json())


if __name__=="__main__":
    unittest.main()
