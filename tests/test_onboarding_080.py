import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch

from media_watch import accounts, collect, onboarding, platform_compat as compat, tags
from media_watch.guard import run_history
from media_watch.mediacrawler import import_export
from media_watch.store import Store
from media_watch.models import Batch

ROOT=Path(__file__).resolve().parents[1]


class Onboarding(unittest.TestCase):
    def test_managed_cli_reuses_index_and_does_not_replace_config(self):
        with TemporaryDirectory() as tmp:
            data=Path(tmp)/"installation with spaces"
            def cli(*args):
                p=subprocess.run([sys.executable,"-m","media_watch","--home",str(data),*args],
                                 cwd=ROOT,capture_output=True,encoding="utf-8",timeout=20)
                self.assertEqual(p.returncode,0,p.stderr)
                return json.loads(p.stdout)
            self.assertEqual(cli("init","--index-only")["mode"],"index_only")
            cli("ingest",str(ROOT/"examples/demo.json"))
            cfg=data/"collector.json"
            cfg.write_text('{"reddit_communities":["Python"]}',encoding="utf-8")
            self.assertEqual(cli("init")["mode"],"existing_config_preserved")
            self.assertEqual(cfg.read_text(encoding="utf-8"),'{"reddit_communities":["Python"]}')
            self.assertEqual(cli("doctor","--index-only")["mode"],"offline_readiness")
            self.assertEqual(cli("query","望京")["items"][0]["native_id"],"apartment-1")

    def test_health_probe_uses_normal_guard_and_requires_ingested_row(self):
        with TemporaryDirectory() as tmp:
            path=Path(tmp)
            store=Store(path/"index")
            (path/"main.py").write_text("",encoding="utf-8")
            cfg=collect.Config(checkout=tmp,python=sys.executable,live_search_platforms=["xhs"])
            self.assertEqual(onboarding.healthcheck(store,cfg,"xhs")["status"],"unverified")
            self.assertEqual(onboarding.healthcheck(store,cfg,"xhs","图书馆")["status"],"login_required")
            with patch("media_watch.collect.live_search",return_value={"status":"ok","posts_observed":1,
                                                                      "indexed_candidate_count":0}):
                self.assertFalse(onboarding.healthcheck(store,cfg,"xhs","图书馆")["live_verified"])

    def test_private_config_round_trip_without_exposing_value(self):
        from media_watch import credentials
        with TemporaryDirectory() as tmp:
            layout=onboarding.Layout.local(tmp)
            with patch("media_watch.credentials.sys.stdin") as terminal, patch("media_watch.credentials.getpass",
                                                                              return_value="test-provider-key"):
                terminal.isatty.return_value=True
                result=credentials.configure(layout,"youtube","set")
            self.assertNotIn("test-provider-key",str(result))
            self.assertEqual(credentials.load(layout)["MEDIA_WATCH_YOUTUBE_API_KEY"],"test-provider-key")
            if compat.WINDOWS:
                self.assertNotIn(b"test-provider-key",(layout.root/"provider-credentials.json.dpapi").read_bytes())
            else:
                self.assertFalse((layout.root/"provider-credentials.json").stat().st_mode&0o077)
            credentials.configure(layout,"youtube","remove")
            self.assertEqual(credentials.load(layout),{})

    def test_cross_process_shared_and_exclusive_lock(self):
        code="""import sys
from media_watch.platform_compat import flock,LOCK_NB
with open(sys.argv[1],'a+') as f:
    try: flock(f,int(sys.argv[2])|LOCK_NB)
    except BlockingIOError: sys.exit(25)
"""
        with TemporaryDirectory() as tmp:
            p=Path(tmp)/"lease"
            def child(mode):
                return subprocess.run([sys.executable,"-c",code,str(p),str(mode)],
                                      cwd=ROOT,timeout=10,capture_output=True).returncode
            with p.open("a+") as f:
                compat.flock(f,compat.LOCK_SH|compat.LOCK_NB)
                self.assertEqual(child(compat.LOCK_SH),0)
                self.assertEqual(child(compat.LOCK_EX),25)
            with p.open("a+") as f:
                compat.flock(f,compat.LOCK_EX)
                self.assertEqual(child(compat.LOCK_SH),25)
            self.assertEqual(child(compat.LOCK_EX),0)

    def test_launcher_exit_cleans_descendant(self):
        with TemporaryDirectory() as tmp:
            ready=Path(tmp)/"ready"
            orphan=Path(tmp)/"orphan"
            code="""import subprocess,sys,time
from pathlib import Path
child="import sys,time; from pathlib import Path; Path(sys.argv[1]).touch(); time.sleep(2); Path(sys.argv[2]).touch()"
subprocess.Popen([sys.executable,'-c',child,*sys.argv[1:]],stdin=subprocess.DEVNULL)
until=time.monotonic()+3
while time.monotonic()<until and not Path(sys.argv[1]).exists(): time.sleep(.02)
"""
            proc=compat.launch_collector([sys.executable,"-c",code,str(ready),str(orphan)],
                                         cwd=tmp,env=os.environ.copy(),leases=())
            self.assertIsNone(collect.wait_with_guard(proc,8)[0])
            self.assertTrue(ready.is_file())
            time.sleep(2)
            self.assertFalse(orphan.exists())


class Tags(unittest.TestCase):
    def test_provenance_separate_from_content_and_human_precedence(self):
        with TemporaryDirectory() as path, patch.dict(os.environ,{"MEDIA_WATCH_TAG_DAILY_LIMIT":"2"}):
            store=Store(Path(path)/"db")
            def ingest(query,body="ferry schedule",count=1):
                batch=import_export("bili",[{"video_id":"25","title":"ferry","desc":body,
                                               "source_keyword":query,"duration":"3:10","liked_count":count}])
                return store.ingest(batch,candidate_limit=1)["candidates"][0]["item_ref"]
            ref=ingest("ferry")
            job=tags.list_untagged(store,"travel-v1","example")["items"][0]
            body_hash=job["content_hash"]
            entry=tags.Assessment(item_ref=ref,content_hash=body_hash,relevance="high",value="medium")
            self.assertEqual(tags.put_tags(store,"travel-v1","example",[entry])["written"],1)
            self.assertEqual(ingest("ferry timetables",count=2),ref)
            self.assertFalse(tags.list_untagged(store,"travel-v1","example")["items"])
            override=tags.Assessment(item_ref=ref,content_hash=body_hash,value="high",origin="human")
            tags.put_tags(store,"travel-v1","human",[override])
            listed=tags.list_tags(store,ref,"travel-v1")
            self.assertEqual({q["query"] for q in listed["queries"]},{"ferry","ferry timetables"})
            self.assertEqual(listed["facts"]["duration_s"],190)
            self.assertEqual(listed["tags"]["value"]["origin"],"human")
            preferred=tags.Filter(rubric="travel-v1",value="high")
            self.assertEqual(store.search("ferry",[],["body"],None,10,None,tags=preferred)["items"][0]["item_ref"],ref)
            ingest("ferry",body="updated ferry schedule")
            self.assertEqual(tags.put_tags(store,"travel-v1","example",[entry])["results"][0]["status"],"stale_content")
            self.assertEqual(set(tags.list_tags(store,ref,"travel-v1")["tags"]),{"value"})
            tags.retag(store,"travel-v1",[ref])
            self.assertTrue(any(not row["active"] for row in tags.list_tags(store,ref,"travel-v1",True)["history"]))
            store.ingest(Batch(source="mediacrawler-bili",items=[],withdrawn_ids=["25"]))
            self.assertEqual(tags.list_tags(store,ref,"travel-v1")["status"],"withdrawn")


class BrowserBridge(unittest.TestCase):
    def test_mcp_bridge_accepts_visible_evidence_and_never_exposes_signed_parameters(self):
        import anyio
        from media_watch.server import make_server
        with TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"index")
            async def exercise():
                mcp=make_server(store)
                tool=await mcp.call_tool("import_browser_observations",{
                    "browser":"ego","platform":"xhs","query":"望京租房","observations":[{
                        "url":"https://www.xiaohongshu.com/explore/test1?xsec_token=private_test_value",
                        "title":"望京","body":"我看的是一居室","comments":[{"text":"实际看房要问电费"}]}]})
                self.assertNotIn("private_test_value",str(tool))
                search=store.search("一居室",["ego-xhs"],["body"],None,10,None)
                item=search["items"][0]
                self.assertEqual(item["url"],"https://www.xiaohongshu.com/explore/test1")
                result=tags.list_tags(store,item["item_ref"],"housing-v1")
                self.assertEqual(result["queries"][0]["query"],"望京租房")

            anyio.run(exercise)


class LoginWeb(unittest.TestCase):
    @unittest.skipUnless(compat.WINDOWS,"Windows collector process environment")
    def test_windows_collector_child_receives_runtime_environment(self):
        inputs={"USERNAME":"media-user","PATHEXT":".COM;.EXE;.BAT;.CMD",
                "PATH":r"C:\Node","PYTHONPATH":"untrusted","AMAP_API_KEY":"private"}
        with patch.dict(os.environ,inputs,clear=True):
            env=compat.collector_environment()
            self.assertEqual(env,{key:inputs[key] for key in ("USERNAME","PATHEXT","PATH")})
        with patch.dict(os.environ,{"USERNAME":"media-user"},clear=True):
            self.assertIn(".EXE",compat.collector_environment()["PATHEXT"])

    @unittest.skipUnless(compat.WINDOWS,"Windows window station API")
    def test_windows_desktop_is_based_on_the_process_window_station(self):
        def find_session(_pid, pointer):
            compat.C.cast(pointer,compat.C.POINTER(compat.W.DWORD)).contents.value=1
            return True

        def visible_flags(_station,_index,pointer,_length,_needed):
            compat.C.cast(pointer,compat.C.POINTER(compat._UserObjectFlags)).contents.flags=1
            return True

        with patch.object(compat,"_session_id",side_effect=find_session), \
                patch.object(compat,"_window_station",return_value=99), \
                patch.object(compat,"_user_object_info",side_effect=visible_flags) as flags:
            self.assertTrue(compat.desktop_available())
            flags.side_effect=None
            flags.return_value=False
            self.assertFalse(compat.desktop_available())

    @patch("media_watch.platform_compat.desktop_available",return_value=False)
    def test_web_login_uses_headless_collector_without_a_desktop(self,_desktop):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            store=Store(root/"index")
            cfg=collect.Config(checkout=tmp,python=sys.executable,live_search_platforms=["wb"])
            (root/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n",encoding="utf-8")
            module=root/"media_platform"/"weibo"
            module.mkdir(parents=True)
            (module/"login.py").write_text("class WeiboLogin:\n    async def begin(self): pass\n",encoding="utf-8")
            (module/"core.py").write_text("class WeiboCrawler:\n    async def search(self): pass\n",encoding="utf-8")
            marker="cXVlcnkgY3JlZGVudGlhbCBleGFtcGxl"
            (root/"main.py").write_text(
                "import sys, time\n"
                "from pathlib import Path\n"
                "assert sys.argv[sys.argv.index('--headless')+1]=='true'\n"
                "print('MEDIA_WATCH_LOGIN:qr_found',file=sys.stderr,flush=True)\n"
                f"print('MEDIA_WATCH_QR:{marker}',file=sys.stderr,flush=True)\n"
                "while not Path('finish').exists(): time.sleep(0.02)\n",
                encoding="utf-8")
            self.assertEqual(collect.login(store,cfg,"wb")["reason"],"no_desktop_session")
            self.assertEqual(run_history(tmp,"wb",5)["runs"],[])
            local=accounts.Accounts(store,cfg)
            try:
                session=local.start("wb")
                for _ in range(150):
                    observed=local.status("wb",session["session_id"])
                    if "qr_png" in observed or observed["state"] not in accounts.ACTIVE:
                        break
                    time.sleep(.02)
                self.assertEqual(observed.get("qr_png"),marker,observed)
                (root/"finish").touch()
                local.sessions["wb"].thread.join(5)
                status=local.status("wb",session["session_id"])
                self.assertEqual((status["state"],status["reason"]),("timeout","timeout"))
                self.assertNotIn("qr_png",status)
                self.assertNotIn(marker,(root/".media-watch-wb-guard.log").read_text(encoding="utf-8"))
                row=local.summary()["accounts"]["wb"]
                self.assertEqual(row["login_hold"]["status"],"cooldown")
            finally:
                local.close()

    def test_http_origin_host_idempotence_and_qr_never_in_summary(self):
        with TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/"index")
            cfg=collect.Config(checkout=tmp,python=sys.executable,live_search_platforms=["xhs"])
            local=accounts.Accounts(store,cfg)
            launches=[]
            marker="cXVlcnkgY3JlZGVudGlhbCBleGFtcGxl"
            def login(*_args,observer=None,cancel=None):
                launches.append(1)
                observer("qr_ready",marker)
                cancel.wait(5)
                return {"status":"cancelled","reason":"login_cancelled"}
            with accounts.LocalHTTP(0,local) as server, patch("media_watch.collect.login",side_effect=login):
                thread=Thread(target=server.serve_forever)
                thread.start()
                def request(path, method="GET", origin=None, host=None):
                    conn=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=5)
                    headers={"Host":host or server.host}
                    if origin:
                        headers["Origin"]=origin
                    if method=="POST":
                        headers["Content-Type"]="application/json"
                    try:
                        conn.request(method,path,"{}" if method=="POST" else None,headers)
                        response=conn.getresponse()
                        self.assertEqual(response.getheader("Cache-Control"),"no-store")
                        return response.status,json.loads(response.read())
                    finally:
                        conn.close()
                try:
                    path="/accounts/xhs/login"
                    origin="http://"+server.host
                    self.assertEqual(request(path,"POST","https://example.org")[0],403)
                    self.assertEqual(request("/accounts",host="example.org")[0],403)
                    s=request(path,"POST",origin)[1]["session_id"]
                    self.assertEqual(request(path,"POST",origin)[1]["session_id"],s)
                    for _ in range(24):
                        result=request(path+"/status?session_id="+s)[1]
                        if result.get("qr_png"):
                            break
                        time.sleep(.02)
                    self.assertEqual(result["qr_png"],marker)
                    self.assertNotIn(marker,json.dumps(request("/accounts")[1]))
                    self.assertEqual(launches,[1])
                finally:
                    local.close()
                    server.shutdown()
                    thread.join()
            self.assertNotIn(marker,json.dumps(local.summary()))
