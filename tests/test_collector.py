"""Run a fake upstream process with the audited MediaCrawler export shape."""
import json
import shutil
import subprocess
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import ValidationError

from media_watch import bili_jobs
from media_watch.collect import Config, Target, collect, live_search, login, resume_platform, wait_with_guard, xhs_search_evidence, known_post, command, xhs_note_url
from media_watch.guard import Limits, State, health, locked_state, run_history
from media_watch.mediacrawler import import_export
from media_watch.store import Store

ROOT=Path(__file__).resolve().parents[1]

FAKE_UPSTREAM=r'''
import json, sys
from pathlib import Path
a=sys.argv
out=Path(a[a.index("--save_data_path")+1])
platform=a[a.index("--platform")+1]
mode=a[a.index("--type")+1]
assert platform=="dy" and mode=="detail" and a[a.index("--specified_id")+1]=="12"
assert a[a.index("--enable_ip_proxy")+1]=="false"
assert not __import__("config").ENABLE_CDP_MODE
parent=out/"douyin"/"jsonl"
parent.mkdir(parents=True)
p={"aweme_id":"12","aweme_type":"68","desc":"固态电池年底投产","create_time":1795626000,
   "creator_hash":"test","comment_count":"1.9万","note_download_url":"https://example.org/img.jpg?token=demo"}
c={"aweme_id":"12","comment_id":"c1","content":"补一句是试产","creator_hash":"test",
   "like_count":"1.1万","sub_comment_count":2,"pictures":"https://example.org/reply.jpg"}
(parent/"detail_contents_2026-11-26.jsonl").write_text(json.dumps(p)+"\n")
(parent/"detail_comments_2026-11-26.jsonl").write_text(json.dumps(c)+"\n")
media=out/"douyin"/"media"/"12"
media.mkdir(parents=True)
payload=Path("fixture.mp4")
if payload.exists():
    (media/"clip.mp4").write_bytes(payload.read_bytes())
else:
    (media/"001.jpg").write_bytes(b"test adapter payload")
'''

FAKE_LIVE_UPSTREAM=r'''
import asyncio,json,sys
from pathlib import Path
args=sys.argv
def value(flag):
    return args[args.index(flag)+1]
platform=value("--platform")
mode=value("--type")
assert value("--crawler_max_notes_count")=="1"
out=Path(value("--save_data_path"))/platform/"jsonl"
out.mkdir(parents=True)
if mode=="detail":
    assert platform=="bili" and value("--specified_id")=="27"
    assert value("--get_comment")==value("--get_sub_comment")==value("--get_media")=="true"
    from types import SimpleNamespace
    from media_platform.bilibili import core
    core.config.SAVE_DATA_PATH=value("--save_data_path")
    selector=core.parse_video_info_from_url("27")
    crawler=core.BilibiliCrawler()
    view=asyncio.run(crawler.get_video_info_task(0,selector.video_id,None))
    asyncio.run(crawler._download_media(view,None))
    (out/"detail_contents_test.jsonl").write_text(json.dumps({"video_id":"27","desc":"视频简介"})+"\n")
    (out/"detail_comments_test.jsonl").write_text(json.dumps({"video_id":"27","comment_id":"c1","content":"我不同意"})+"\n")
    sys.exit(0)
assert mode=="search"
assert value("--get_comment")==value("--get_media")=="false"
phrase=value("--keywords")
if platform=="bili":
    import httpx
    from media_platform.bilibili.client import BilibiliClient
    async def wire(request):
        return httpx.Response(200)
    async def search():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            await client.get("https://api.bilibili.com/x/web-interface/nav")
            __import__("config").SAVE_DATA_PATH=value("--save_data_path")
            await BilibiliClient(client).search_video_by_keyword(keyword=phrase, page=1)
    asyncio.run(search())
    assert phrase=="北海新鲜海鲜"
    raise AssertionError("discovery must stop before scheduling details")
elif platform=="wb":
    assert phrase=="固态电池 年底试产"
    assert __import__("config").WEIBO_SEARCH_TYPE=="real_time"
    posts=[{"note_id":"42","content":"企业试产的消息"}]
else:
    raise AssertionError("platform not enabled")
(out/"search_contents_2026-11-26.jsonl").write_text("".join(json.dumps(row)+"\n" for row in posts))
'''

FAKE_GUARD_UPSTREAM=r'''
import asyncio, sys
from pathlib import Path
import httpx
a=sys.argv
native_id=a[a.index("--specified_id")+1]
async def wire_handler(request):
    with Path("sends.txt").open("a") as f:
        f.write("request\n")
    if native_id=="12":
        return httpx.Response(403)
    if native_id=="14":
        return httpx.Response(429,headers={"Retry-After":"1200"})
    return httpx.Response(200,json={"code":0})
async def main():
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire_handler)) as c:
        for _ in range(10):
            try:
                await c.get("https://api.bilibili.com/sample")
            except Exception:
                continue
asyncio.run(main())
'''


class Collector(unittest.TestCase):
    def test_media_redirect_is_not_followed_inside_httpx(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            (root/'config.py').write_text('CRAWLER_MAX_SLEEP_SEC=0\n')
            (root/'main.py').write_text('''import asyncio,httpx
from pathlib import Path
async def wire(request):
    with Path('hosts.txt').open('a') as f: f.write(request.url.host+'\\n')
    return httpx.Response(302,headers={'Location':'https://second.example/file'})
async def main():
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire),follow_redirects=True) as client:
        response=await client.get('https://first.example/file')
        assert response.status_code==302
asyncio.run(main())
''')
            target=Target(platform='xhs',mode='detail',selector='https://www.xiaohongshu.com/explore/abcd1234abcd1234abcd1234?xsec_token=test&xsec_source=pc_search',posts=1,media=True)
            cfg=Config(checkout=d,python=sys.executable,require_saved_login=False,targets={'x':target})
            result=collect(Store(root/'index.sqlite3'),cfg,'x')
            self.assertEqual(result['observed_platform_httpx_sends'],1)
            self.assertEqual((root/'hosts.txt').read_text().splitlines(),['first.example'])

    def test_xhs_known_post_keeps_access_parameters_out_of_process_arguments_and_index(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            (root/'config.py').write_text('CRAWLER_MAX_SLEEP_SEC=0\n')
            (root/'main.py').write_text('''import json,os,sys
from pathlib import Path
a=sys.argv
url=a[a.index('--specified_id')+1]
assert 'xsec_token=secret123' in url
assert 'MEDIA_WATCH_EPHEMERAL_SELECTOR' not in os.environ
out=Path(a[a.index('--save_data_path')+1])/'xhs'/'jsonl'
out.mkdir(parents=True)
(out/'detail_contents_1.jsonl').write_text(json.dumps({'note_id':'abcd1234abcd1234abcd1234','note_url':url,'desc':'visible text'})+'\\n')
(out/'detail_comments_1.jsonl').write_text(json.dumps({'note_id':'abcd1234abcd1234abcd1234','comment_id':'c1','content':'visible comment'})+'\\n')
print('token secret123',file=sys.stderr)
''')
            url='https://www.xiaohongshu.com/explore/abcd1234abcd1234abcd1234?xsec_token=secret123&xsec_source=pc_search'
            cfg=Config(checkout=d,python=sys.executable,detail_platforms=['xhs'],require_saved_login=False)
            target=Target(platform='xhs',mode='detail',selector=url,posts=1,comments=1)
            self.assertNotIn('secret123',str(command(cfg,target,root,hide_selector=True)))
            store=Store(root/'index.sqlite3')
            result=known_post(store,cfg,'xhs',url,1,False,False)
            self.assertEqual(result['posts_observed'],1)
            self.assertNotIn('secret123',str(result))
            item=result['items'][0]
            self.assertNotIn('secret123',str(store.item(item['item_ref'],None)))
            self.assertNotIn('secret123',(root/'.media-watch-xhs-guard.log').read_text())
            self.assertEqual(store.page(item['item_ref'],'comments',None,20,None)['items'][0]['text'],'visible comment')
            self.assertEqual(known_post(store,cfg,'xhs','https://www.xiaohongshu.com/explore/abcd1234abcd1234abcd1234',1,False,False)['reason'],
                             'xhs_direct_note_url_with_access_parameters_required')
            self.assertEqual(xhs_note_url(url.replace('/explore/','/search_result/')),url)
            self.assertIsNone(xhs_note_url(url.replace('www.xiaohongshu.com','xiaohongshu.com.example.com')))

    def test_media_cdn_refusal_stops_platform_run(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            (root/'config.py').write_text('CRAWLER_MAX_SLEEP_SEC=0\n')
            (root/'main.py').write_text('''import asyncio,httpx
from pathlib import Path
async def wire(request):
    with Path('sends.txt').open('a') as f: f.write('request\\n')
    return httpx.Response(403)
async def main():
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        for _ in range(5):
            try: await client.get('https://media-cdn.example/image.jpg')
            except Exception: continue
asyncio.run(main())
''')
            cfg=Config(checkout=d,python=sys.executable,require_saved_login=False,
                       targets={'x':Target(platform='xhs',mode='detail',selector='https://www.xiaohongshu.com/explore/abcd1234abcd1234abcd1234?xsec_token=test&xsec_source=pc_search',posts=1,media=True)})
            result=collect(Store(root/'index.sqlite3'),cfg,'x')
            self.assertEqual(result['status'],'paused')
            self.assertEqual(result['observed_platform_httpx_sends'],1)
            self.assertEqual(result['observed_httpx_scope'],'all_httpx_in_media_run')
            self.assertEqual((root/'sends.txt').read_text().splitlines(),['request'])

    def test_xhs_search_evidence_uses_guarded_bounded_single_run(self):
        with TemporaryDirectory() as d:
            store=Store(Path(d)/'db')
            cfg=Config(checkout=d,python=sys.executable,live_search_platforms=['xhs'])
            with patch('media_watch.collect._collect',return_value={'status':'partial','items':[]}) as collect_run:
                result=xhs_search_evidence(store,cfg,'成都租房',5,False)
            args=collect_run.call_args
            target=args.args[3]
            self.assertEqual((target.platform,target.mode,target.posts,target.comments,target.replies),('xhs','search',5,5,False))
            self.assertTrue(args.kwargs['interactive_search'])
            self.assertIn('comment_replies',result['not_covered'])
            with patch('media_watch.collect._collect') as collect_run:
                self.assertEqual(xhs_search_evidence(store,cfg,'-bad',5,False)['status'],'invalid_query')
                collect_run.assert_not_called()

    def test_xhs_search_evidence_imports_comments_without_tokens(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            (root/'config.py').write_text('CRAWLER_MAX_SLEEP_SEC=0\n')
            module=root/'media_platform'/'xhs'
            module.mkdir(parents=True)
            (module/'client.py').write_text("class XiaoHongShuClient:\n    async def get_note_by_keyword(self):\n        return {'items':[{'id':str(i),'model_type':'note'} for i in range(7)],'has_more':False}\n")
            (root/'main.py').write_text('''import asyncio,json,sys
from pathlib import Path
from media_platform.xhs.client import XiaoHongShuClient
a=sys.argv
assert a[a.index("--get_comment")+1]=="true" and a[a.index("--get_sub_comment")+1]=="false"
rows=asyncio.run(XiaoHongShuClient().get_note_by_keyword())["items"]
out=Path(a[a.index("--save_data_path")+1])/"xhs"/"jsonl"
out.mkdir(parents=True)
posts=[{"note_id":row["id"],"desc":"rental firsthand","note_url":"https://www.xiaohongshu.com/explore/"+row["id"]+"?xsec_token=private_token"} for row in rows]
comments=[{"note_id":row["id"],"comment_id":"c"+row["id"],"content":"actual comment"} for row in rows]
(out/"search_contents_1.jsonl").write_text("".join(json.dumps(x)+"\\n" for x in posts))
(out/"search_comments_1.jsonl").write_text("".join(json.dumps(x)+"\\n" for x in comments))
print("xsec_token=private_token",file=sys.stderr)
''')
            store=Store(root/'data'/'db')
            cfg=Config(checkout=d,python=sys.executable,live_search_platforms=['xhs'],require_saved_login=False)
            result=xhs_search_evidence(store,cfg,'rental',5,False)
            self.assertEqual(result['posts_observed'],5)
            self.assertEqual(result['comments_observed'],5)
            self.assertNotIn('private_token',str(result))
            item=result['items'][0]
            self.assertNotIn('private_token',str(store.item(item['item_ref'],None)))
            self.assertEqual(store.page(item['item_ref'],'comments',None,20,None)['items'][0]['text'],'actual comment')
            self.assertNotIn('private_token',(root/'.media-watch-xhs-guard.log').read_text())

    def test_upstream_log_keeps_only_safe_markers_and_still_detects_blocks(self):
        with TemporaryDirectory() as d:
            log=Path(d)/'stderr.log'
            program="import sys,time; print('note xsec_token=private_token user private text',file=sys.stderr,flush=True); print('MEDIA_WATCH_HTTPX_COUNT:3',file=sys.stderr,flush=True); print('access denied cookie=secret',file=sys.stderr,flush=True); time.sleep(1)"
            from media_watch.platform_compat import launch_collector
            process=launch_collector([sys.executable,'-c',program],cwd=d,env=os.environ.copy(),leases=())
            reason,_=wait_with_guard(process,5,stderr_log=str(log))
            self.assertEqual(reason,'platform_block_signal')
            output=log.read_text()
            self.assertIn('MEDIA_WATCH_HTTPX_COUNT:3',output)
            self.assertIn('MEDIA_WATCH_OBSERVED:platform_block',output)
            self.assertNotIn('private_token',output)
            self.assertNotIn('private text',output)
            self.assertNotIn('secret',output)

    def test_different_platforms_overlap_with_independent_budgets(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            (root/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
            (root/"media_platform"/"weibo").mkdir(parents=True)
            (root/"media_platform"/"zhihu").mkdir()
            (root/"media_platform"/"tieba").mkdir()
            for module,cls in (("weibo","WeiboClient"),("zhihu","ZhiHuClient"),("tieba","BaiduTieBaClient")):
                method="get_notes_by_keyword" if module=="tieba" else "get_note_by_keyword"
                (root/"media_platform"/module/"client.py").write_text(
                    f"class {cls}:\n    async def {method}(self): return []\n")
            (root/"main.py").write_text("""
import json,sys,time
from pathlib import Path
def arg(name): return sys.argv[sys.argv.index(name)+1]
p=arg("--platform")
Path(p+"-started").touch()
if p in ("wb","zhihu"):
    other="zhihu" if p=="wb" else "wb"
    until=time.monotonic()+7
    while not Path(other+"-started").exists() and time.monotonic()<until: time.sleep(.02)
    assert Path(other+"-started").exists()
    until=time.monotonic()+7
    while not Path("continue").exists() and time.monotonic()<until: time.sleep(.02)
    assert Path("continue").exists()
out=Path(arg("--save_data_path"))/p/"jsonl"
out.mkdir(parents=True)
record={"content_id":"42","content_type":"answer","content_url":"https://www.zhihu.com/question/10/answer/42","content_text":"花市"} if p=="zhihu" else {"note_id":"42","desc":"花市"}
(out/"search_contents_test.jsonl").write_text(json.dumps(record)+"\\n")
""")
            cfg=Config(checkout=str(root),python=sys.executable,deadline_seconds=18,require_saved_login=False,
                       live_search_platforms=["wb","zhihu","tieba"],limits=Limits(max_platform_runs_per_hour=1))
            store=Store(root/"record.sqlite3")
            def search(p):
                return live_search(store,cfg,p,"花市",10,False,None)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures=[pool.submit(search,p) for p in ("wb","zhihu")]
                try:
                    deadline=time.monotonic()+8
                    while not all((root/(p+"-started")).exists() for p in ("wb","zhihu")) and time.monotonic()<deadline:
                        time.sleep(.02)
                    self.assertTrue(all((root/(p+"-started")).exists() for p in ("wb","zhihu")))
                    self.assertEqual(search("wb")["reason"],"platform_in_progress")
                    self.assertEqual(search("tieba")["reason"],"parallel_capacity")
                    self.assertEqual(len(run_history(cfg.checkout,None,10)["runs"]),2)
                finally:
                    (root/"continue").touch()
                self.assertEqual([f.result()["posts_observed"] for f in futures],[1,1])
            self.assertEqual(search("wb")["reason"],"platform_hour")
            self.assertEqual(search("zhihu")["reason"],"platform_hour")
            self.assertEqual(search("tieba")["posts_observed"],1)
            rows=run_history(cfg.checkout,None,10)["runs"]
            self.assertEqual({(m["platform"],m["status"]) for m in rows},
                             {("wb","partial"),("zhihu","partial"),("tieba","partial")})

    @patch("media_watch.platform_compat.desktop_available",return_value=True)
    def test_missing_login_does_not_reserve_a_run_and_expired_login_hands_off(self,_desktop):
        with TemporaryDirectory() as d:
            root=Path(d)
            (root/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
            module=root/"media_platform"/"weibo"
            module.mkdir(parents=True)
            (module/"client.py").write_text("class WeiboClient:\n    async def get_note_by_keyword(self): return {}\n")
            (module/"login.py").write_text("class WeiboLogin:\n    async def begin(self): return None\n")
            (module/"core.py").write_text("""
from pathlib import Path
class WeiboCrawler:
    @property
    def wb_client(self): return self
    async def pong(self): return not Path("session-unverified").exists()
    async def search(self): raise AssertionError()
""")
            (root/"main.py").write_text("""
import asyncio,sys
from pathlib import Path
from media_platform.weibo.login import WeiboLogin
from media_platform.weibo.core import WeiboCrawler
manual=sys.argv[sys.argv.index("--headless")+1]=="false"
if manual: Path("browser_data/wb_user_data_dir").mkdir(parents=True,exist_ok=True)
asyncio.run(WeiboLogin().begin())
asyncio.run(WeiboCrawler().search())
""")
            cfg=Config(checkout=str(root),python=sys.executable,deadline_seconds=10,live_search_platforms=["wb"])
            store=Store(root/"record.sqlite3")
            def search():
                return live_search(store,cfg,"wb","花市",10,False,None)
            self.assertEqual(search()["reason"],"saved_browser_profile_missing")
            self.assertEqual(run_history(cfg.checkout,None,10)["runs"],[])
            self.assertEqual(login(store,cfg,"wb")["status"],"ok")
            with locked_state(cfg.checkout) as (state,save):
                state.attempts["wb"][0]-=cfg.limits.min_platform_interval_seconds+5
                save()
            self.assertEqual(search()["status"],"login_required")
            self.assertEqual(search()["reason"],"login_required")
            with locked_state(cfg.checkout) as (state,save):
                state.attempts["wb"]=[n-cfg.limits.min_platform_interval_seconds-5 for n in state.attempts["wb"]]
                save()
            self.assertEqual(login(store,cfg,"wb")["status"],"ok")
            self.assertEqual(health(cfg.checkout,cfg.limits,time.time())["wb"]["next_run"]["status"],"rate_limited")
            with locked_state(cfg.checkout) as (state,save):
                state.attempts["wb"]=[n-3605 for n in state.attempts["wb"]]
                save()
            (root/"session-unverified").touch()
            failed=login(store,cfg,"wb")
            self.assertEqual((failed["reason"],failed["login_stage"],failed["retry_after_seconds"]),
                             ("login_session_unverified","checking_session",900))
            self.assertEqual(health(cfg.checkout,cfg.limits,time.time())["wb"]["next_run"]["status"],"cooldown")

    def test_platform_rate_limit_honors_retry_after_and_stores_earlier_exports(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            (root/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
            export=r"""
import json,sys
from pathlib import Path
out=Path(sys.argv[sys.argv.index("--save_data_path")+1])/"bili"/"jsonl"
out.mkdir(parents=True)
(out/"detail_contents_test.jsonl").write_text(json.dumps({"video_id":"14","desc":"已保存的样本"})+"\n")
"""
            (root/"main.py").write_text(export+FAKE_GUARD_UPSTREAM)
            cfg=Config(checkout=str(root),python=sys.executable,require_saved_login=False,
                       targets={"limited":Target(platform="bili",mode="detail",selector="14")},
                       limits=Limits(failure_cooldown_seconds=300))
            store=Store(root/"record.sqlite3")
            result=collect(store,cfg,"limited")
            self.assertEqual((result["status"],result["retry_after_seconds"],result["posts_observed"]),
                             ("rate_limited",1200,1))
            self.assertEqual((root/"sends.txt").read_text().splitlines(),["request"])
            self.assertEqual(collect(store,cfg,"limited")["reason"],"platform_rate_limit")
            self.assertEqual(len(store.search("已保存的样本",[],["body"],None,10,None)["items"]),1)
            self.assertEqual(run_history(cfg.checkout,"bili",1)["runs"][0]["platform_retry_after_seconds"],1200)

    def test_setup_failure_and_ambiguous_empty_are_distinct(self):
        for code, expected, kind, delay in [
                ("raise ModuleNotFoundError('local dependency')","failed","local_setup",None),
                ("pass","unverified_empty","unverified_empty",300),
                ("raise RuntimeError('unclassified exit')","failed","collector_error",300)]:
            with self.subTest(kind=kind), TemporaryDirectory() as d:
                root=Path(d)
                (root/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
                (root/"main.py").write_text(code)
                cfg=Config(checkout=str(root),python=sys.executable,require_saved_login=False,
                           targets={"sample":Target(platform="dy",mode="detail",selector="12")},
                           limits=Limits(failure_cooldown_seconds=300))
                result=collect(Store(root/"record.sqlite3"),cfg,"sample")
                self.assertEqual((result["status"],result["failure_kind"],result.get("retry_after_seconds")),
                                 (expected,kind,delay))

    def test_bili_fixed_search_bounds_detail_fanout_and_keeps_results_at_budget(self):
        # The upstream page can contain 20 candidates regardless of its CLI limit,
        # and its export happens only after all detail tasks finish.
        with TemporaryDirectory() as d:
            root=Path(d)
            checkout=root/"checkout"
            module=checkout/"media_platform"/"bilibili"
            module.mkdir(parents=True)
            (checkout/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
            (module/"client.py").write_text("""
class BilibiliClient:
    def __init__(self, client):
        self.http=client
    async def search_video_by_keyword(self):
        await self.http.get("https://api.bilibili.com/x/web-interface/wbi/search/type?keyword=private")
        return {"result":[{"aid":n} for n in range(1,21)]}
""")
            (module/"core.py").write_text("""
class BilibiliCrawler:
    def __init__(self, client):
        self.http=client
    async def get_video_info_task(self, aid, bvid, semaphore):
        async with semaphore:
            await self.http.get(f"https://api.bilibili.com/x/web-interface/view/detail?aid={aid}")
            return {"video_id":str(aid),"desc":"样本正文"}
""")
            (checkout/"main.py").write_text("""
import asyncio,json,sys
from pathlib import Path
import httpx
from media_platform.bilibili.client import BilibiliClient
from media_platform.bilibili.core import BilibiliCrawler
args=sys.argv
out=Path(args[args.index("--save_data_path")+1])
assert int(args[args.index("--crawler_max_notes_count")+1])<20
async def wire(request):
    return httpx.Response(200)
async def run():
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as http:
        await http.get("https://api.bilibili.com/x/web-interface/nav")
        results=await BilibiliClient(http).search_video_by_keyword()
        crawler=BilibiliCrawler(http)
        gate=asyncio.Semaphore(1)
        rows=await asyncio.gather(*(crawler.get_video_info_task(row["aid"],"",gate)
                                    for row in results["result"]))
        folder=out/"bili"/"jsonl"
        folder.mkdir(parents=True)
        (folder/"search_contents_test.jsonl").write_text(
            "".join(json.dumps(row)+"\\n" for row in rows if row is not None))
asyncio.run(run())
""")
            for cap,expected,reason in [(18,5,None),(6,4,"http_budget")]:
                with self.subTest(cap=cap):
                    # Separate guards for these independent simulated runs.
                    run_checkout=root/f"checkout-{cap}"
                    shutil.copytree(checkout,run_checkout)
                    cfg=Config(checkout=str(run_checkout),python=sys.executable,deadline_seconds=10,require_saved_login=False,
                               limits=Limits(max_httpx_requests_per_run=cap),
                               targets={"sample":Target(platform="bili",mode="search",
                                                        selector="测试",posts=20)})
                    store=Store(root/f"store-{cap}.sqlite3")
                    result=collect(store,cfg,"sample")
                    self.assertEqual(result["sample_post_cap"],5)
                    self.assertEqual(result["posts_observed"],expected)
                    self.assertEqual(result["observed_platform_httpx_sends"],expected+2)
                    self.assertEqual(result["observed_platform_httpx_by_group"],
                                     {"nav":1,"search":1,"detail":expected})
                    self.assertEqual(result["reason"],reason)
                    hits=store.search("样本正文",[],["body"],None,10,None)
                    self.assertEqual(len(hits["items"]),expected)

    def test_account_limit_persists_and_stops_requests(self):
        with TemporaryDirectory() as d:
            directory=Path(d)
            checkout=directory/"checkout"
            checkout.mkdir()
            (checkout/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
            (checkout/"main.py").write_text(FAKE_GUARD_UPSTREAM)
            cfg=Config(checkout=str(checkout),python=sys.executable,deadline_seconds=20,require_saved_login=False,
                       targets={"blocked":Target(platform="bili",mode="detail",selector="12"),
                                "budget":Target(platform="bili",mode="detail",selector="13")},
                       limits=Limits(max_httpx_requests_per_run=6))
            store=Store(directory/"store.sqlite3")
            hit=collect(store,cfg,"blocked")
            self.assertEqual(hit["status"],"paused")
            self.assertEqual((checkout/"sends.txt").read_text().splitlines(),["request"])
            self.assertEqual(health(cfg.checkout,cfg.limits,time.time())["bili"]["next_run"]["status"],"paused")
            self.assertEqual(collect(Store(directory/"another.sqlite3"),cfg,"budget")["status"],"paused")
            self.assertEqual(resume_platform(cfg,"bili")["status"],"resumed")
            self.assertEqual(collect(store,cfg,"budget")["reason"],"platform_interval")
            from media_watch.guard import locked_state
            with locked_state(cfg.checkout) as (state,save):
                state.attempts["bili"][0] -= cfg.limits.min_platform_interval_seconds+1
                save()
            result=collect(store,cfg,"budget")
            self.assertEqual(result["status"],"request_budget_reached")
            self.assertEqual(result["observed_platform_httpx_sends"],6)
            self.assertEqual(len((checkout/"sends.txt").read_text().splitlines()),7)
            first,second=run_history(cfg.checkout,"bili",10)["runs"][::-1]
            self.assertEqual((first["status"],first["httpx_sends"],first["bili_send_gap_seconds"]),("paused",1,1))
            self.assertEqual((second["httpx_sends"],second["bili_send_gap_seconds"]),(6,2))
            self.assertEqual(len(run_history(cfg.checkout,"bili",20)["runs"]),2)

    def test_rolling_budgets_and_platform_states_are_independent(self):
        limits=Limits()
        now=100000.0
        self.assertEqual(State(attempts={"bili":[now-800,now-600,now-400]}).check("bili",now,limits)["reason"],"platform_hour")
        self.assertEqual(State(attempts={"bili":[now-(i+1)*4000 for i in range(12)]}).check("bili",now,limits)["reason"],"platform_day")
        state=State(attempts={"bili":[now-800,now-600,now-400],"wb":[now-1000,now-500],
                              "ks":[now-(i+1)*3800 for i in range(12)]},
                    cooldown={"bili":now+90},paused={"wb":"platform_block_signal"})
        self.assertEqual(state.check("bili",now,limits)["status"],"cooldown")
        self.assertEqual(state.check("wb",now,limits)["status"],"paused")
        self.assertEqual(state.check("ks",now,limits)["reason"],"platform_day")
        self.assertIsNone(state.check("xhs",now,limits))
        self.assertIsNone(state.check("dy",now,limits))
        legacy=Limits.model_validate({"max_shared_runs_per_hour":1,"max_shared_runs_per_day":1,
                                     "max_platform_runs_per_hour":2})
        self.assertNotIn("max_shared_runs_per_hour",legacy.model_dump())
        self.assertEqual(legacy.max_platform_runs_per_hour,2)
        self.assertIsNone(state.check("xhs",now,legacy))
        state=State(attempts={"bili":[now-800,now-600]})
        self.assertIsNone(state.check("bili",now,limits))
        self.assertEqual(state.check("bili",now,limits,background=True)["reason"],"reserved_for_interactive_platform_hour")
        self.assertEqual(state.pace("bili",now,limits),(2,3))
        self.assertEqual(state.pace("bili",now+3600,limits),(0,1))
        self.assertEqual(state.pace("bili",now,Limits(adaptive_bili_pacing=False)),(2,1))

    def test_failure_backoff_is_persistent_and_resets_after_success(self):
        with self.assertRaises(ValidationError):
            Limits(failure_cooldown_seconds=299)
        state=State()
        limits=Limits()
        current=100000.0
        for streak,delay in enumerate((900,1800,3600,3600),1):
            failed={"status":"unverified_empty","reason":"empty_or_unverified","failure_kind":"unverified_empty"}
            state.record_outcome("wb",current,limits,failed)
            self.assertEqual((failed["failure_streak"],failed["retry_after_seconds"]),(streak,delay))
            state=State.model_validate_json(state.model_dump_json())
            self.assertEqual(state.check("wb",current,limits)["retry_after_seconds"],delay)
            self.assertIsNone(state.check("xhs",current,limits))
            current+=delay
        state.record_outcome("wb",current,limits,{"status":"partial","posts_observed":5,"reason":"http_budget"})
        self.assertEqual(state.failure_streaks["wb"],4)
        state.record_outcome("wb",current,limits,{"status":"partial","posts_observed":1,"reason":None})
        self.assertNotIn("wb",state.failure_streaks)
        self.assertIsNone(state.check("wb",current,limits))
        limited={"status":"rate_limited","reason":"platform_rate_limit","failure_kind":"platform_rate_limit"}
        state.record_outcome("wb",current,Limits(failure_cooldown_seconds=300),limited)
        self.assertEqual(limited["retry_after_seconds"],900)

    def test_search_job_preserves_leads_and_schedules_after_platform_delay(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            cfg=Config(checkout=str(root),python=sys.executable,live_search_platforms=["bili"])
            store=Store(root/"record.sqlite3")
            job=bili_jobs.enqueue_search(store,cfg,[{"query":"样本","page":1,"latest":False}])
            limited={"status":"rate_limited","reason":"platform_rate_limit","retry_after_seconds":1200,
                     "posts_observed":1,"items":[{"item_ref":"sample-1","title":"样本线索"}],"has_more":True}
            before=time.time()
            with patch.object(bili_jobs,"live_search",return_value=limited) as search:
                bili_jobs.step(store,cfg)
                bili_jobs.step(store,cfg)
            search.assert_called_once()
            saved=bili_jobs.status(store,job["job_id"])
            self.assertEqual(saved["status"],"rate_limited")
            self.assertGreaterEqual(saved["next_check_at_epoch"],before+1200)
            self.assertEqual(saved["items"][0]["leads"][0]["item_ref"],"sample-1")

    def test_agent_can_search_new_phrases_without_named_targets(self):
        with TemporaryDirectory() as d:
            root=Path(d)
            checkout=root/"checkout"
            checkout.mkdir()
            (checkout/"main.py").write_text(FAKE_LIVE_UPSTREAM)
            (checkout/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
            bili=checkout/"media_platform"/"bilibili"
            bili.mkdir(parents=True)
            weibo=bili.parent/"weibo"
            weibo.mkdir()
            (weibo/"client.py").write_text(
                'class WeiboClient:\n    async def get_note_by_keyword(self):\n        return {"result": list(range(9))}\n')
            (bili/"field.py").write_text(
                'class SearchOrderType:\n    LAST_PUBLISH="pubdate"\n    DEFAULT=""\n')
            (bili/"client.py").write_text("""
class BilibiliClient:
    def __init__(self,http):
        self.http=http
    async def search_video_by_keyword(self,keyword,page,order):
        await self.http.get("https://api.bilibili.com/x/web-interface/wbi/search/type")
        if keyword=="没有匹配的视频":
            return {"numResults":0,"numPages":0,"result":None}
        if keyword=="第二页":
            assert page==2 and order=="pubdate"
        else:
            assert page==1 and order==""
        return {"numPages":4,"result":[{"aid":27+n,"bvid":"BV27x"+str(n),"type":"video",
                "title":"<em class=keyword>当地市场</em>的探访","description":"北海几处地方",
                "author":"创作者","mid":333+n,"pubdate":1795626000,
                "pic":"//i0.hdslb.com/search-cover.jpg"} for n in range(20)]}
""")
            (checkout/"tools").mkdir()
            (checkout/"tools"/"user_hash.py").write_text(
                'def anonymize_user_id(mid): return str(mid)+"-fake"\ndef mask_nickname(name): return "***"\n')
            (checkout/"media_platform"/"bilibili"/"core.py").write_text("""
from pathlib import Path
import config
def parse_video_info_from_url(selector):
    raise AssertionError("numeric ID should be handled by adapter")
class BilibiliCrawler:
    async def get_video_info_task(self,aid,bvid,semaphore):
        assert aid==27 and not bvid
        return {"View":{"aid":27,"bvid":"BV27"}}
    async def _download_media(self,video_item,semaphore):
        folder=Path(config.SAVE_DATA_PATH)/"bili"/"media"/video_item["View"]["bvid"]
        folder.mkdir(parents=True)
        (folder/"video.mp4").write_bytes(b"test fixture")
""")
            cfg=Config(checkout=str(checkout),python=sys.executable,deadline_seconds=10,require_saved_login=False,
                       limits=Limits(min_bili_httpx_interval_seconds=0.5),
                       live_search_platforms=["bili","wb"],detail_platforms=["bili"])
            config=root/"collector.json"
            config.write_text(cfg.model_dump_json(exclude_unset=True))
            db=root/"store.sqlite3"
            # An old matching post is searchable but must not be returned as a live candidate.
            Store(db).ingest(import_export("bili",[{"video_id":"3","title":"北海新鲜海鲜","desc":"历史样本"}]))

            async def exercise():
                params=StdioServerParameters(command=sys.executable,env=dict(os.environ),cwd=ROOT,
                    args=["-m","media_watch","--db",str(db),"serve","--collector-config",str(config)])
                async with stdio_client(params) as (reader,writer), ClientSession(reader,writer) as client:
                    await client.initialize()
                    async def call(tool,**args):
                        reply=await client.call_tool(tool,args)
                        self.assertFalse(reply.isError,str(reply))
                        return reply.structuredContent
                    check=await call("list_collectors")
                    self.assertEqual(check["targets"],[])
                    self.assertEqual(check["live_search_platforms"],["bili","wb"])
                    self.assertEqual((await call("live_search",platform="dy",query="测试"))["status"],
                                     "platform_not_enabled")
                    self.assertIn("page",check["live_search_native_filters"]["wb"])
                    self.assertEqual((await call("live_search",platform="bili",query="   "))["status"],
                                     "invalid_query")
                    found=await call("live_search",platform="bili",query="北海新鲜海鲜",limit=1)
                    self.assertEqual(found["scope"],"live_platform_sample")
                    self.assertEqual(found["status"],"ok")
                    self.assertEqual(found["posts_observed"],20)
                    self.assertEqual(found["observed_platform_httpx_by_group"],{"nav":1,"search":1})
                    self.assertEqual(found["indexed_candidate_count"],20)
                    self.assertTrue(found["has_more"])
                    self.assertTrue(found["candidates_truncated"])
                    [item]=found["items"]
                    self.assertEqual(item["native_id"],"27")
                    self.assertEqual(item["title"],"当地市场的探访")
                    body=await call("get_evidence",item_ref=item["item_ref"],snapshot_ref=item["snapshot_ref"],
                                    section="body")
                    self.assertEqual(body["items"][0]["text"],"北海几处地方")
                    again=await call("live_search",platform="bili",query="另一个新短语")
                    self.assertEqual(again["status"],"rate_limited")
                    self.assertEqual(again["items"],[])
                    self.assertGreater(again["retry_after_seconds"],0)
                    job=await call("queue_bili_evidence",item_refs=[item["item_ref"]],comments=2,replies=True,media=True)
                    self.assertEqual(job["status"],"queued")
                    self.assertEqual((await call("queue_bili_evidence",item_refs=[item["item_ref"]],comments=2,
                                                 replies=True,media=True))["job_id"],job["job_id"])
                    self.assertEqual((await call("fetch_detail",item_ref=item["item_ref"],media=True))["status"],"rate_limited")
                    # A separate worker/store instance can recover the persisted request.
                    reopened=Store(db)
                    bili_jobs.step(reopened,cfg)
                    wait=bili_jobs.status(reopened,job["job_id"])
                    self.assertEqual(wait["status"],"rate_limited")
                    self.assertEqual(wait["items"][0]["attempts"],0)
                    with locked_state(cfg.checkout) as (state,save):
                        state.attempts["bili"][0]-=cfg.limits.min_platform_interval_seconds+5
                        save()
                    with reopened.connect(write=True) as conn:
                        conn.execute("UPDATE bili_evidence_jobs SET next_at=0")
                    bili_jobs.step(reopened,cfg)
                    detail=await call("get_bili_research_job",job_id=job["job_id"])
                    self.assertEqual(detail["status"],"partial")
                    self.assertEqual(detail["items"][0]["root_comments_seen"],1)
                    self.assertEqual(len(detail["items"][0]["video_asset_ids"]),1)
                    attachment=await call("get_evidence",item_ref=item["item_ref"],section="attachments")
                    self.assertEqual(attachment["items"][0]["value"]["kind"],"video")
                    self.assertEqual((await call("fetch_detail",item_ref=item["item_ref"],media=True))["status"],"rate_limited")
                    with locked_state(cfg.checkout) as (state,save):
                        state.attempts["bili"]=[]
                        save()
                    second=await call("live_search",platform="bili",query="第二页",page=2,latest=True)
                    self.assertEqual(second["page"],2)
                    self.assertEqual(second["candidate_order"],"published_time")
                    body=await call("get_evidence",item_ref=item["item_ref"],section="body")
                    self.assertEqual(body["items"][0]["text"],"视频简介")
                    self.assertEqual(len((await call("get_evidence",item_ref=item["item_ref"],section="comments"))["items"]),1)
                    with locked_state(cfg.checkout) as (state,save):
                        state.attempts["bili"]=[]
                        save()
                    empty=await call("live_search",platform="bili",query="没有匹配的视频")
                    self.assertEqual((empty["status"],empty["items"],empty["has_more"]),("ok",[],False))
                    plan=await call("queue_bili_search",searches=[{"query":"北海新鲜海鲜"},
                                                               {"query":"第二页","page":2,"latest":True}])
                    self.assertEqual(plan["counts"]["pending"],2)
                    bili_jobs.step(reopened,cfg)
                    self.assertEqual(bili_jobs.status(reopened,plan["job_id"])["status"],"rate_limited")
                    with locked_state(cfg.checkout) as (state,save):
                        state.attempts["bili"][0]-=cfg.limits.min_platform_interval_seconds+5
                        save()
                    with reopened.connect(write=True) as conn:
                        conn.execute("UPDATE bili_evidence_jobs SET next_at=0 WHERE id=?",(plan["job_id"],))
                    bili_jobs.step(reopened,cfg)
                    active=await call("get_bili_research_job",job_id=plan["job_id"])
                    self.assertEqual(active["counts"],{"pending":1,"ok":1,"partial":0})
                    self.assertEqual(len(active["items"][0]["leads"]),20)
                    reports=await call("get_collection_history",platform="bili")
                    self.assertEqual(reports["runs"][0]["phase"],"discovery")
                    self.assertEqual(reports["runs"][0]["bili_send_gap_seconds"],1.5)
                    stopped=await call("cancel_bili_research_job",job_id=plan["job_id"])
                    self.assertEqual(stopped["status"],"cancelled")
                    self.assertEqual(len(stopped["items"][0]["leads"]),20)
                    other=await call("live_search",platform="wb",query="固态电池 年底试产",latest=True)
                    self.assertTrue(other["native_filters"]["latest"])
                    self.assertEqual(other["items"][0]["native_id"],"42")
            anyio.run(exercise)

    def test_export_shapes_from_all_seven_platforms(self):
        cases=[
            ("xhs",{"note_id":"1","type":"normal","desc":"原帖","tag_list":"固态电池",
                    "image_list":"https://example.org/a.jpg,https://example.org/b.jpg"},
                   {"note_id":"1"}, "tag_list", "attachments"),
            ("dy",{"aweme_id":"2","desc":"原帖","aweme_type":"0","comment_count":"1.9万"},
                  {"aweme_id":"2"},"aweme_type","metrics"),
            ("ks",{"video_id":"K3","desc":"原帖","video_type":"video","viewd_count":"9"},
                  {"video_id":"K3"},"video_type","metrics"),
            ("bili",{"video_id":"4","desc":"原帖","video_type":"video","video_danmaku":"6"},
                    {"video_id":"4"},"video_type","metrics"),
            ("wb",{"note_id":"5","content":"原帖","source_keyword":"采集关键词","comments_count":"7"},
                  {"note_id":"5"},"source_keyword","metrics"),
            ("tieba",{"note_id":"6","desc":"原帖","tieba_name":"样本吧","total_replay_num":8},
                     {"note_id":"6"},"tieba_name","metrics"),
            ("zhihu",{"content_id":"7","content_type":"answer","content_text":"原帖","voteup_count":9,
                      "content_url":"https://www.zhihu.com/question/10/answer/7"},
                     {"content_id":"7","content_type":"answer"},"content_type","metrics"),
        ]
        for platform,post,comment,field,section in cases:
            with self.subTest(platform=platform):
                batch=import_export(platform,[dict(post,creator_hash="poster")],
                    [dict(comment,comment_id="c1",content="回复",parent_comment_id="p1",
                          creator_hash="poster",publish_time=1795626000)])
                [item]=batch.items
                self.assertTrue(item.url.startswith("https://"))
                self.assertEqual(item.sections["body"][0].text,"原帖")
                if field=="source_keyword":
                    self.assertEqual(batch.query_provenance[item.id],[post[field]])
                else:
                    self.assertIn(field,[row.field_name for row in item.sections["platform_fields"]])
                self.assertTrue(item.sections[section])
                self.assertEqual(item.sections["comments"][0].parent_id,"p1")
                self.assertTrue(item.sections["comments"][0].is_creator)

    def test_sdk_collection_saved_evidence_and_rate_limit(self):
        with TemporaryDirectory() as d:
            directory=Path(d)
            checkout=directory/"checkout"
            checkout.mkdir()
            (checkout/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
            (checkout/"main.py").write_text(FAKE_UPSTREAM)
            ffmpeg=shutil.which("ffmpeg")
            if ffmpeg:
                subprocess.run([ffmpeg,"-v","error","-f","lavfi","-i","color=blue:s=64x48:d=1",
                                "-c:v","mpeg4",str(checkout/"fixture.mp4")],check=True)
            cfg=Config(checkout=str(checkout),python=sys.executable,deadline_seconds=10,require_saved_login=False,
                       targets={"video":Target(platform="dy",mode="detail",selector="12",comments=5,media=True)})
            config=directory/"collector.json"
            config.write_text(cfg.model_dump_json())
            db=directory/"data"/"store.sqlite3"

            async def exercise():
                p=StdioServerParameters(command=sys.executable,env=dict(os.environ),cwd=ROOT,
                    args=["-m","media_watch","--db",str(db),"serve","--collector-config",str(config)])
                async with stdio_client(p) as (reader,writer), ClientSession(reader,writer) as client:
                    await client.initialize()
                    async def tool(tool_name,**kw):
                        result=await client.call_tool(tool_name,kw)
                        self.assertFalse(result.isError,str(result))
                        return result.structuredContent
                    first=await tool("collect_target",name="video")
                    self.assertEqual(first["posts_observed"],1)
                    self.assertEqual(first["media"]["files_indexed"],1)
                    self.assertEqual((await tool("collect_target",name="video"))["status"],"rate_limited")
                    check=await tool("list_collectors")
                    self.assertEqual(check["targets"][0]["last_run"]["changed"],1)
                    results=await tool("search",query="量产",alternatives=["投产"],exclude=["招聘"],
                                       published_after="2026-11-25T00:00:00+08:00")
                    item,=results["items"]
                    self.assertEqual(item["matches"][0]["match_term"],"投产")
                    ref=item["item_ref"]
                    comments=await tool("get_evidence",item_ref=ref,section="comments",evidence_id="c1")
                    row,=comments["items"]
                    self.assertEqual(row["value"]["like_count"]["count"],11000)
                    self.assertEqual(row["value"]["sub_comment_count"]["count"],2)
                    self.assertTrue(row["is_creator"])
                    meta=await tool("get_item",item_ref=ref)
                    self.assertEqual(meta["coverage"]["comments"]["platform_reported_count"],19000)
                    assets=await tool("get_evidence",item_ref=ref,section="attachments")
                    [file]=[a["value"] for a in assets["items"] if "local_path" in a["value"]]
                    self.assertTrue(Path(file["local_path"]).is_file())
                    self.assertFalse(file["content_analyzed"])
                    if ffmpeg:
                        [asset]=[a for a in assets["items"] if a["value"]==file]
                        frame=await client.call_tool("preview_media",{"item_ref":ref,"evidence_id":asset["id"],"at_ms":250})
                        self.assertFalse(frame.isError)
                        self.assertEqual(json.loads(frame.content[0].text)["requested_at_ms"],250)
                        self.assertEqual(frame.content[1].mimeType,"image/jpeg")
                    patch=import_export("dy",[{"aweme_id":"12","creator_hash":"test","desc":"固态电池年底投产",
                                              "note_download_url":"https://example.org/img.jpg",
                                              "source_keyword":"伪命中"}])
                    Store(db).ingest(patch)
                    assets=await tool("get_evidence",item_ref=ref,section="attachments")
                    self.assertTrue(any(a["value"].get("local_path")==file["local_path"] for a in assets["items"]))
                    self.assertEqual((await tool("search",query="伪命中"))["items"],[])
                    self.assertEqual((await tool("search",query="投产",exclude=["电池"]))["items"],[])
            anyio.run(exercise)

    def test_detector_keeps_observed_parent_across_samples(self):
        with TemporaryDirectory() as d:
            s=Store(Path(d)/"test.sqlite")
            post={"aweme_id":"12","desc":"某条原帖"}
            parent={"aweme_id":"12","comment_id":"a","content":"一方的关键反例"}
            reply={"aweme_id":"12","comment_id":"b","content":"另一方的回应","parent_comment_id":"a"}
            s.ingest(import_export("dy",[post],[parent]))
            s.ingest(import_export("dy",[post],[reply]))
            s.ingest(import_export("dy",[post],[]))
            result=s.search("关键反例",[],["comments"],None,5,None)
            [item]=result["items"]
            page=s.page(item["item_ref"],"comments",None,10,None)
            self.assertEqual([r["id"] for r in page["items"]],["a","b"])
            self.assertEqual(page["items"][1]["parent_id"],"a")
            s.failed("mediacrawler-dy","no_new_batch")
            self.assertEqual(s.search("不存在",[],["body"],None,5,None)["status"],"partial")

    def test_restricted_targets(self):
        with self.assertRaises(ValidationError):
            Target(platform="dy",mode="detail",selector="https://douyin.com.example.org/video/2")
        with self.assertRaises(ValidationError):
            Target(platform="xhs",mode="creator",selector="123")
