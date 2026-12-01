"""Media 0.7.3 acceptance: real stdio/FFmpeg, temporary vault, no live accounts."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from media_watch.collect import Config, MediaPolicy, fetch_detail, retain_media
from media_watch import __version__
from media_watch.media import manifest
from media_watch.mediacrawler import import_export
from media_watch.models import Batch
from media_watch.store import Store

ROOT=Path(__file__).resolve().parents[1]
HAS_FFMPEG=all(shutil.which(tool) for tool in ("ffmpeg","ffprobe"))
SRT="1\n00:00:01,000 --> 00:00:03,125\n这里具体讲了提示注入的风险\n"

CORE=r'''
import httpx
def parse_video_info_from_url(selector):
    raise AssertionError("numeric selector should use the collector adapter")
class BilibiliCrawler:
    async def get_video_info_task(self,aid,bvid,semaphore):
        assert (aid,bvid)==(27,"")
        return {"View":{"aid":27,"cid":4,"bvid":"BV1Q541167Qg","duration":66}}
    async def get_video_play_url_task(self,aid,cid,semaphore,fnval):
        assert (aid,cid,fnval)==(27,4,4048)
        async with httpx.AsyncClient() as client:
            return (await client.get("https://api.bilibili.com/x/player/wbi/playurl")).json()
    async def _download_media(self,*args):
        raise AssertionError("whole-video fallback must not execute")
'''

UPSTREAM=r'''
import asyncio, json, sys
from pathlib import Path
import config, httpx
from media_platform.bilibili import core
from media_platform.bilibili.login import BilibiliLogin
def value(flag):
    return sys.argv[sys.argv.index(flag)+1]

class Audio(httpx.AsyncByteStream):
    async def __aiter__(self):
        with Path("fixture.m4a").open("rb") as fh:
            while block:=fh.read(4096):
                yield block

async def wire(request):
    if request.url.host=="api.bilibili.com":
        assert request.url.path=="/x/player/wbi/playurl"
        return httpx.Response(200,json={"dash":{"audio":[{"base_url":"https://fixture.bilivideo.com/audio.m4s"}],
            "video":[{"base_url":"https://fixture.bilivideo.com/video.m4s"}]}})
    assert str(request.url)=="https://fixture.bilivideo.com/audio.m4s"
    assert request.headers["Referer"]=="https://www.bilibili.com/"
    mode=Path("response-mode").read_text()
    if mode=="rate":
        return httpx.Response(429,headers={"Retry-After":"61"})
    headers={"Content-Length":str(Path("fixture.m4a").stat().st_size)} if mode=="ok" else {}
    return httpx.Response(200,headers=headers,stream=Audio())

def new_client(*args,**kwargs):
    kwargs["transport"]=httpx.MockTransport(wire)
    return real_client(*args,**kwargs)
real_client=httpx.AsyncClient
httpx.AsyncClient=new_client

async def run():
    assert value("--headless")=="true" and value("--get_media")=="true"
    assert value("--specified_id")=="27"
    if Path("response-mode").read_text()=="expired":
        await BilibiliLogin().begin()
        raise AssertionError("expired session must stop before any download")
    config.SAVE_DATA_PATH=value("--save_data_path")
    parent=Path(config.SAVE_DATA_PATH)/"bili"/"jsonl"
    parent.mkdir(parents=True)
    (parent/"detail_contents_test.jsonl").write_text(json.dumps(
        {"video_id":"27","title":"口播证据","video_cover_url":"https://example.org/cover.jpg"})+"\n")
    crawler=core.BilibiliCrawler()
    selector=core.parse_video_info_from_url("27")
    await crawler._download_media(await crawler.get_video_info_task(0,selector.video_id,None),None)
asyncio.run(run())
'''


class MediaAcceptance(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.db=self.root/"isolated.sqlite3"
        self.store=Store(self.db)

    def tone(self,name="fixture.m4a",duration=66,freq=430):
        path=self.root/name
        subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i",
                        f"sine=frequency={freq}:duration={duration}","-c:a","aac","-b:a","24k",str(path)],
                       check=True,capture_output=True)
        return path

    def seed(self,kind="cover"):
        post={"id":"sample","title":"研究样本","url":"https://example.org/sample",
              "sections":{"attachments":[{"id":"ref","text":"资源","origin":"source",
                   "url":"https://example.org/resource","value":{"kind":kind}}]},
              "coverage":{"attachments":{"state":"sampled"}}}
        result=self.store.ingest(Batch.model_validate({"source":"fixture","items":[post]}),candidate_limit=1)
        return result["candidates"][0]["item_ref"]

    def cli(self,*args):
        out=subprocess.run([sys.executable,"-E","-m","media_watch","--db",str(self.db),*map(str,args)],
                           check=True,capture_output=True,text=True,cwd=ROOT)
        return json.loads(out.stdout)

    def stdio(self,run):
        async def check():
            params=StdioServerParameters(command=sys.executable,cwd=ROOT,
                                         args=["-E","-m","media_watch","--db",str(self.db),"serve"])
            async with stdio_client(params) as (r,w),ClientSession(r,w) as session:
                hello=await session.initialize()
                self.assertEqual(hello.serverInfo.version,__version__)
                async def call(tool,**kwargs):
                    reply=await session.call_tool(tool,kwargs)
                    self.assertFalse(reply.isError,str(reply))
                    return reply.structuredContent
                await run(call)
        anyio.run(check)

    @unittest.skipUnless(HAS_FFMPEG,"requires FFmpeg and FFprobe")
    def test_audio_windows_over_stdio(self):
        ref=self.seed()
        audio=self.tone()
        source=self.cli("attach-file",ref,audio)
        asset=source["evidence_id"]
        async def run(call):
            args={"item_ref":ref,"evidence_id":asset}
            mf=await call("get_media_manifest",item_ref=ref)
            retained=next(x for x in mf["assets"] if x["evidence_id"]==asset)
            self.assertEqual((retained["state"],retained["kind"]),("local_file","audio"))
            self.assertGreater(retained["bytes"],0)
            self.assertGreater(retained["duration_ms"],65000)
            self.assertTrue(Path(retained["path"]).is_file())
            clip=await call("extract_media_audio",**args,start_ms=0,duration_ms=60000)
            self.assertEqual(clip["status"],"ok",clip)
            self.assertEqual(clip["source_window_ms"],[0,60000])
            self.assertEqual(clip["source_asset_id"],asset)
            path=Path(clip["path"])
            self.assertEqual(path.parent,self.root/"media-watch-assets")
            measured=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_entries",
                          "stream=channels,sample_rate:format=duration","-of","json",path]))
            self.assertEqual(measured["streams"],[{"sample_rate":"16000","channels":1}])
            self.assertTrue(59<=float(measured["format"]["duration"])<=62)
            self.assertEqual(clip["duration_ms"],round(float(measured["format"]["duration"])*1000))
            nested=await call("extract_media_audio",item_ref=ref,evidence_id=clip["asset_id"],
                              start_ms=59900,duration_ms=1000)
            self.assertEqual(nested["source_window_ms"],[59900,60000])
            self.assertEqual(nested["source_asset_id"],asset)
            nested_invalid=await call("extract_media_audio",item_ref=ref,evidence_id=clip["asset_id"],start_ms=60000)
            self.assertEqual(nested_invalid["status"],"window_out_of_range")
            self.assertEqual((await call("extract_media_audio",**args,start_ms=90000))["status"],"window_out_of_range")
            legacy=await call("extract_media_audio",**args,start_seconds=1,seconds=2)
            self.assertEqual(legacy["source_window_ms"],[1000,3000])
            self.assertEqual((await call("extract_media_audio",**args,start_ms=1,seconds=2))["status"],"invalid_window")
            missing=await call("extract_media_audio",item_ref=ref,evidence_id="ref")
            self.assertEqual(missing["status"],"asset_not_retained")
            self.assertEqual((await call("transcribe_media",**args))["status"],"transcription_not_configured")
            self.assertEqual((await call("attach_captions",item_ref=ref,asset_id=clip["asset_id"],
                                         text=SRT,origin="asr"))["status"],"invalid_captions")
            saved=await call("attach_captions",item_ref=ref,asset_id=asset,text=SRT,origin="asr",offset_ms=1000)
            self.assertEqual((saved["status"],saved["transcript_start_ms"]),("ok",2000))
        self.stdio(run)

    def test_external_and_reference_captions_are_timed_searchable_and_idempotent(self):
        ref=self.seed()
        sid="external:0123456789abcdef"
        sidecar=self.root/"sample.srt"
        sidecar.write_text(SRT,encoding="utf-8")
        first=self.cli("attach-captions","fixture","sample",sid,sidecar,"--origin","asr","--offset-ms","2500",
                       "--source-url","https://example.org/sample")
        self.assertEqual((first["segments"],first["ranges"],first["transcript_start_ms"],first["transcript_end_ms"]),
                         (1,1,3500,5625))

        async def run(call):
            again=await call("attach_captions",item_ref=ref,asset_id=sid,origin="asr",offset_ms=2500,
                             source_url="https://example.org/sample",text=SRT)
            self.assertEqual((again["segments"],again["changed"],again["snapshot_ref"]),(1,0,first["snapshot_ref"]))
            revised=await call("attach_captions",item_ref=ref,asset_id=sid,origin="asr",offset_ms=2500,
                               source_url="https://example.org/sample",text=SRT.replace("风险","常见风险"))
            self.assertEqual((revised["status"],revised["segments"],revised["changed"]),("ok",1,1))
            self.assertEqual((await call("get_item",item_ref=ref))["transcription_state"],"external_asr")
            self.assertEqual((await call("get_media_manifest",item_ref=ref))["transcription_state"],"external_asr")
            found,=(await call("search",query="提示注入",sections=["transcript"]))["items"]
            match,=found["matches"]
            self.assertEqual((match["start_ms"],match["end_ms"],match["asset_id"]),(3500,5625,sid))
            self.assertIn("常见风险",match["excerpt"])
            self.assertEqual((await call("attach_captions",item_ref=ref,asset_id="ref",text=SRT))["status"],
                             "invalid_captions")
            self.assertEqual((await call("attach_captions",item_ref=ref,asset_id="external:fedcba9876543210",
                                         text=SRT,origin="asr"))["status"],"invalid_captions")
            self.seed("audio")
            counted=await call("attach_captions",item_ref=ref,asset_id="ref",text=SRT,origin="caption",
                               platform_caption=True,source_url="https://example.org/official.vtt")
            self.assertEqual(counted["status"],"ok")
            mf=await call("get_media_manifest",item_ref=ref)
            self.assertEqual((mf["transcription_state"],mf["transcription_sources"]),
                             ("mixed",["external_asr","platform_caption"]))
            self.assertIsNone(mf["assets"][0]["path"])
        self.stdio(run)

    @unittest.skipUnless(HAS_FFMPEG,"requires FFmpeg and FFprobe")
    def test_retention_cap_refuses_new_file_and_explicit_purge_preserves_transcript(self):
        ref=self.seed("audio")
        first=self.tone("first.m4a",2)
        second=self.tone("second.m4a",2,580)
        src=self.root/"staging"/"sample"
        src.mkdir(parents=True)
        shutil.copyfile(first,src/"first.m4a")
        (src/"ignored.mp4").write_bytes(b"does not get probed")
        batch=Batch.model_validate({"source":"fixture","items":[{"id":"sample","title":"研究样本",
                                    "url":"https://example.org/sample","sections":{},"coverage":{}}]})
        cap=MediaPolicy(vault_cap_bytes=first.stat().st_size+32)
        stored,stats=retain_media(self.store,batch,src.parent,policy=cap,selected=cap.selected("bili"))
        self.assertEqual(stats["skip_reasons"],{"excluded_kind":1})
        self.store.ingest(stored)
        entry,=manifest(self.store,ref)["assets"]
        path=Path(entry["path"])
        self.assertEqual(entry["state"],"local_file")
        sidecar=self.root/"clip.srt"
        sidecar.write_text(SRT,encoding="utf-8")
        self.cli("attach-captions","fixture","sample",entry["evidence_id"],sidecar,"--origin","asr")
        (src/"first.m4a").unlink()
        shutil.copyfile(second,src/"second.m4a")
        _,stats=retain_media(self.store,batch,src.parent,policy=cap,selected=cap.selected("bili"))
        self.assertEqual(stats["skip_reasons"],{"vault_capacity":1,"excluded_kind":1})
        self.assertTrue(path.exists())
        old=time.time()-2*86400
        os.utime(path,(old,old))
        self.assertEqual(self.cli("purge-media","--older-than",1)["removed_files"],1)
        after=manifest(self.store,ref)
        self.assertEqual(after["transcription_state"],"external_asr")
        self.assertEqual(after["assets"][0]["state"],"unavailable")
        self.assertIsNone(after["assets"][0]["path"])

    @unittest.skipUnless(HAS_FFMPEG,"requires FFmpeg and FFprobe")
    def test_bili_native_audio_end_to_end_without_network(self):
        fixture=self.tone()
        batch=import_export("bili",[{"video_id":"27","title":"口播证据"}])
        ref=self.store.ingest(batch,candidate_limit=1)["candidates"][0]["item_ref"]
        for mode in ("missing","expired","ok","oversize","rate"):
            with self.subTest(mode=mode):
                root=self.root/mode
                package=root/"media_platform"/"bilibili"
                package.mkdir(parents=True)
                (root/"config.py").write_text("CRAWLER_MAX_SLEEP_SEC=0\n")
                (root/"main.py").write_text(UPSTREAM)
                (root/"response-mode").write_text(mode)
                shutil.copyfile(fixture,root/"fixture.m4a")
                (package/"core.py").write_text(CORE)
                (package/"login.py").write_text("class BilibiliLogin:\n async def begin(self): raise AssertionError()\n")
                (package/"media.py").write_text("DASH_FNVAL=4048\ndef pick_audio_stream(r): return r['dash']['audio'][0]\n")
                if mode!="missing":
                    (root/"browser_data"/"bili_user_data_dir").mkdir(parents=True)
                cfg=Config(checkout=str(root),python=sys.executable,detail_platforms=["bili"],require_saved_login=False,
                           media=MediaPolicy(per_item_max_bytes=8192 if mode=="oversize" else 31457280))
                result=fetch_detail(self.store,cfg,ref,0,False,True)
                log=root/".media-watch-bili-guard.log"
                diagnostic=(result,log.read_text() if log.exists() else None)
                if mode in {"missing","expired"}:
                    self.assertEqual(result["status"],"login_required",diagnostic)
                    self.assertEqual(result.get("observed_platform_httpx_sends",0),0)
                    continue
                self.assertIn("media_video_not_retained",result["not_covered"])
                self.assertEqual(result["observed_platform_httpx_sends"],2,diagnostic)
                self.assertEqual(result["observed_platform_httpx_by_group"],{"playurl":1,"media_audio":1},result)
                if mode=="ok":
                    self.assertEqual(result["media"]["file_kinds"],{"audio":1},result)
                    self.assertEqual(result["media_state"],"audio_retained")
                    assets=manifest(self.store,ref)["assets"]
                    media,=[x for x in assets if x["state"]=="local_file"]
                    self.assertEqual(media["kind"],"audio")
                    self.assertGreater(media["duration_ms"],0)
                    self.assertEqual(Path(media["path"]).read_bytes(),fixture.read_bytes())
                elif mode=="oversize":
                    self.assertEqual(result["media"]["skip_reasons"],{"item_byte_limit":1})
                    self.assertEqual(result["media"]["files_indexed"],0)
                else:
                    self.assertEqual(result["status"],"rate_limited")
                    self.assertEqual(result["platform_retry_after_seconds"],61)


if __name__=="__main__":
    unittest.main()
