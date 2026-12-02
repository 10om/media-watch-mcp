"""Run the owner-configured MediaCrawler checkout for fixed and interactive targets."""
from collections import Counter, defaultdict
from . import platform_compat as compat
import hashlib
import shutil
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event, Thread
import time
from typing import Literal, Optional
from urllib.parse import urlsplit, parse_qs, urlencode

from pydantic import Field, ValidationError, model_validator

from .guard import Limits, RunBusy, RunLog, locked_state, run_locks
from .mediacrawler import first, import_export, PROFILES
from .models import Batch, Record
from .store import dump, now

Platform = Literal["xhs","dy","bili","zhihu","ks","wb","tieba"]
DIRECT_DOMAINS = {
    "xhs":("xiaohongshu.com",), "dy":("douyin.com",), "bili":("bilibili.com",),
    "zhihu":("zhihu.com",), "ks":("kuaishou.com",), "wb":("weibo.com","weibo.cn"), "tieba":("tieba.baidu.com",),
}
MAX_EXPORT = 16 * 1024 * 1024
LIVE_POSTS_CAP = 5
# MediaCrawler AsyncFileWriter writes exports under its full platform names
# (douyin/kuaishou), while collector targets use the short slugs (dy/ks).
MC_EXPORT_PLATFORM = {"dy": "douyin", "ks": "kuaishou"}
BILI_PAGE_SIZE = 20
NATIVE_LATEST = {"bili","xhs","wb","tieba"}
PAGE_SEARCH = {"bili","wb","tieba","zhihu"}
SEARCH_SAMPLE_CAPS = {"bili":20,"wb":10,"zhihu":20,"xhs":5,"dy":5,"ks":5,"tieba":5}
BILI_REQUEST_GROUPS = frozenset({"nav","search","detail","creator","comments","playurl","media_audio","other"})
MEDIA_CAP=256*1024*1024
MediaKind=Literal["audio","video","image"]


def xhs_note_url(value):
    try:
        url=urlsplit(value)
        if url.scheme!='https' or url.netloc not in ('xiaohongshu.com','www.xiaohongshu.com'):
            return None
        match=re.fullmatch(r'/(?:explore|search_result|discovery/item)/([a-f0-9]{24})/?',url.path)
        if not match:
            return None
        params=parse_qs(url.query,keep_blank_values=True)
        token=params.get('xsec_token',[])
        source=params.get('xsec_source',[])
        if len(token)!=1 or len(source)!=1 or not re.fullmatch(r'[A-Za-z0-9_+/=-]{1,512}',token[0]) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',source[0]):
            return None
        return 'https://www.xiaohongshu.com/explore/'+match[1]+'?'+urlencode({'xsec_token':token[0],'xsec_source':source[0]})
    except ValueError:
        return None


class MediaPolicy(Record):
    retain: bool=True
    kinds: list[MediaKind]=Field(default_factory=lambda:["audio"],max_length=3)
    platforms: dict[Platform,list[MediaKind]]=Field(default_factory=dict)
    per_item_max_bytes: int=Field(default=30*1024*1024,ge=1,le=MEDIA_CAP)
    per_item_max_seconds: int=Field(default=1800,ge=1,le=43200)
    vault_cap_bytes: int=Field(default=MEDIA_CAP,ge=1,le=MEDIA_CAP)

    def selected(self,platform):
        return set(self.platforms.get(platform,self.kinds)) if self.retain else set()


class Target(Record):
    platform: Platform
    mode: Literal["search","detail","creator"]
    selector: str = Field(min_length=1, max_length=1200)
    posts: int = Field(default=20,ge=1,le=30)
    comments: int = Field(default=0,ge=0,le=10)
    replies: bool = False
    media: bool = False
    latest: bool = False
    publish_days: Optional[Literal[1,7,180]]=None

    @model_validator(mode="after")
    def allowed(self):
        if self.selector.startswith("-") or "," in self.selector or any(ord(c)<32 for c in self.selector):
            raise ValueError("provide one clean selector per target")
        if self.mode!="search":
            if "://" in self.selector:
                url=urlsplit(self.selector)
                host=url.hostname or ""
                if url.scheme!="https" or url.username is not None or url.port not in (None,443) or not any(
                        host==d or host.endswith("."+d) for d in DIRECT_DOMAINS[self.platform]):
                    raise ValueError("only direct platform HTTPS URLs are accepted")
            elif not re.fullmatch(r"[A-Za-z0-9_.-]+",self.selector):
                raise ValueError("use a direct platform URL or native ID")
        if self.mode=="creator" and (self.comments or self.media):
            raise ValueError("creator polling does not automatically expand comments or media")
        if self.mode=="creator" and self.platform=="xhs" and not re.fullmatch(
                r"(?:https://(?:www\.)?xiaohongshu\.com/user/profile/)?[a-f0-9]{24}(?:\?[^#\s]*)?",self.selector):
            raise ValueError("use a Xiaohongshu profile URL or native user ID")
        if self.mode=='detail' and self.platform=='xhs' and not xhs_note_url(self.selector):
            raise ValueError('Xiaohongshu detail requires a direct note URL with access parameters')
        if self.replies and not self.comments:
            raise ValueError("replies need comments")
        if self.media and self.platform in {"tieba","zhihu"}:
            raise ValueError("upstream does not download media for this source")
        if self.latest and (self.mode!="search" or self.platform not in NATIVE_LATEST):
            raise ValueError("native latest is enabled for Bilibili/XHS/Weibo/Tieba search only")
        if self.publish_days is not None and (self.platform!="dy" or self.mode!="search"):
            raise ValueError("native publish_days is only enabled for Douyin search")
        return self


class Deadlines(Record):
    search: Optional[int]=Field(default=None,ge=5,le=900)
    detail: Optional[int]=Field(default=None,ge=5,le=900)
    comments: Optional[int]=Field(default=None,ge=5,le=900)


class Config(Record):
    checkout: str = ""
    python: str = ""
    browser_path: str = ""
    deadline_seconds: int=Field(default=80,ge=10,le=120)
    deadline: Optional[Deadlines]=None
    bili_media_deadline_seconds: int=Field(default=240,ge=30,le=360)
    require_saved_login: bool=True
    targets: dict[str,Target] = Field(default_factory=dict,max_length=20)
    live_search_platforms: list[Platform] = Field(default_factory=list,max_length=7)
    detail_platforms: list[Platform] = Field(default_factory=list,max_length=7)
    session_labels: dict[Platform,str]=Field(default_factory=dict,max_length=7)
    speech: Optional[dict[Literal["model","whisper"],str]]=None
    media: Optional[MediaPolicy]=None
    reddit_communities: list[str] = Field(default_factory=list,max_length=8)
    limits: Limits = Field(default_factory=Limits)

    @model_validator(mode="after")
    def paths(self):
        from .reddit import COMMUNITY
        if any(not re.fullmatch(r'[a-zA-Z0-9_-]{1,40}',label) for label in self.session_labels.values()):
            raise ValueError('session labels must be short anonymous identifiers')
        if (any(not COMMUNITY.fullmatch(x) for x in self.reddit_communities) or
                len({x.casefold() for x in self.reddit_communities})!=len(self.reddit_communities)):
            raise ValueError("configure unique Reddit community names")
        uses_mc=bool(self.targets or self.live_search_platforms or self.detail_platforms)
        if (uses_mc or self.checkout or self.python) and (
                not Path(self.checkout).is_absolute() or not Path(self.python).is_absolute()):
            raise ValueError("checkout and python must be absolute paths")
        if self.browser_path and not Path(self.browser_path).is_absolute():
            raise ValueError("browser_path must be absolute")
        if any(not re.fullmatch(r"[a-z][a-z0-9_-]{0,40}",k) for k in self.targets):
            raise ValueError("invalid collector target name")
        if len(set(self.live_search_platforms))!=len(self.live_search_platforms):
            raise ValueError("repeated live search platform")
        if self.speech is not None and (set(self.speech)!={"model","whisper"} or
                                        any(not Path(p).is_absolute() for p in self.speech.values())):
            raise ValueError("speech needs absolute model and whisper paths")
        if not self.targets and not self.live_search_platforms and not self.detail_platforms and not self.speech and not self.reddit_communities:
            raise ValueError("configure fixed targets or enable live search platforms")
        return self

    @classmethod
    def load(cls,path):
        with Path(path).open("rb") as f:
            raw=f.read(64*1024+1)
        if len(raw)>64*1024:
            raise ValueError("collector config too large")
        return cls.model_validate_json(raw)


def profile_path(cfg, platform):
    return Path(cfg.checkout) / "browser_data" / f"{platform}_user_data_dir"


def login_status(cfg, platform):
    profile = profile_path(cfg, platform)
    try:
        if not compat.plain_directory(profile.parent) or not compat.plain_directory(profile):
            return "profile_unsafe"
    except FileNotFoundError:
        return "profile_missing"
    except OSError:
        return "profile_unsafe"
    marker = profile / ".platform"
    try:
        info = marker.lstat()
        import stat
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 32 or
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return "profile_legacy_unverified"
        with marker.open("rb") as file:
            origin = file.read(32).strip().decode("ascii")
    except (OSError, UnicodeError):
        return "profile_legacy_unverified"
    if origin not in {"win32", "darwin", "linux", sys.platform}:
        return "profile_legacy_unverified"
    return "profile_present_unverified" if origin == sys.platform else "profile_incompatible"


def isolate_incompatible_profile(cfg, platform):
    """Caller owns the platform lease. Preserve the directory for manual recovery."""
    from uuid import uuid4
    if login_status(cfg,platform)!="profile_incompatible":
        return False
    path=profile_path(cfg,platform)
    path.rename(path.with_name(f"{path.name}.incompatible-{time.strftime('%Y%m%d')}-{uuid4().hex[:8]}"))
    return True


# Only this fixed code runs inside the supplied checkout. No shared config file
# is rewritten and no arguments are interpolated into source.
BOOT = r"""
import asyncio, json, os, runpy, signal, sys
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
import threading
import time
opts=json.loads(os.environ.pop('MEDIA_WATCH_UPSTREAM_OPTIONS'))
secret_selector=os.environ.pop('MEDIA_WATCH_EPHEMERAL_SELECTOR',None)
if secret_selector is not None:
    flag='--specified_id' if opts['mode']=='detail' else '--creator_id'
    sys.argv[sys.argv.index(flag)+1]=secret_selector
# Bound an orphaned MC child if the MCP process is force-quit. The inherited
# checkout lock keeps a restarted worker out until this child has exited.
if hasattr(signal,'alarm'):
    signal.alarm(opts['deadline']+2)
import httpx
requests=0
request_groups={}
send_lock=threading.Lock()
last_bili_send=None
refusal_reason=None
stacks=set()
def mark(name, value):
    os.write(2, ('MEDIA_WATCH_'+name+':'+str(value)+'\n').encode('ascii'))
class NetworkStackObserver:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in ('requests','aiohttp','urllib3','playwright') and fullname not in stacks:
            stacks.add(fullname)
            mark('STACK',fullname)
sys.meta_path.insert(0,NetworkStackObserver())
def flush_count():
    if request_groups:
        mark('HTTPX_GROUPS',json.dumps(request_groups))
    mark('HTTPX_COUNT',requests)
def terminate(sig, frame):
    flush_count()
    raise SystemExit(128+sig)
signal.signal(signal.SIGTERM,terminate)
if hasattr(signal,'SIGALRM'):
    signal.signal(signal.SIGALRM,terminate)
import config
def bili_request_group(path):
    if path=='/x/web-interface/nav':
        return 'nav'
    if path=='/x/web-interface/wbi/search/type':
        return 'search'
    if path=='/x/web-interface/view/detail':
        return 'detail'
    if path.startswith('/x/space/'):
        return 'creator'
    if path.startswith(('/x/v2/reply','/x/v1/dm/')):
        return 'comments'
    if path.startswith(('/x/player/wbi/playurl','/x/player/playurl')):
        return 'playurl'
    return 'other'
class StopCollection(BaseException):
    pass
def retry_after_seconds(value):
    if not value or len(value)>64:
        return 0
    value=value.strip()
    if value.isascii() and value.isdecimal() and len(value)<=12:
        return int(value)
    try:
        at=parsedate_to_datetime(value)
        if at.tzinfo is None:
            at=at.replace(tzinfo=timezone.utc)
        return max(0,ceil((at-datetime.now(timezone.utc)).total_seconds()))
    except (ValueError,TypeError,OverflowError):
        return 0
original_async_send=httpx.AsyncClient.send
original_sync_send=httpx.Client.send
def is_scoped(request):
    host=request.url.host or ''
    return bool(opts['media']) or bool(request.extensions.get('media_watch_audio')) or any(
        host==d or host.endswith('.'+d) for d in opts['domains'])
def try_reserve(request):
    global requests,last_bili_send
    with send_lock:
        if refusal_reason:
            raise StopCollection(refusal_reason)
        if requests>=opts['httpx_cap']:
            raise StopCollection('http_budget')
        if opts['platform']=='bili':
            current=time.monotonic()
            wait=(last_bili_send+opts['bili_send_interval']-current) if last_bili_send is not None else 0
            if wait>0:
                return wait
            last_bili_send=current
            group='media_audio' if request.extensions.get('media_watch_audio') else bili_request_group(request.url.path)
            request_groups[group]=request_groups.get(group,0)+1
        requests+=1
        mark('HTTPX_PROGRESS',requests)
        return 0
def refusal(response):
    if response.status_code==429:
        return 'platform_rate_limit:'+str(retry_after_seconds(response.headers.get('Retry-After')))
    if response.status_code in (401,403,461,471) or (opts['platform']=='bili' and response.status_code==412):
        return 'platform_block'
    codes={'bili':{'-352','-412'},'xhs':{'300011','300012'}}.get(opts['platform'])
    if codes and 'json' in response.headers.get('content-type',''):
        try:
            data=response.json()
        except (ValueError,httpx.ResponseNotRead):
            return None
        if isinstance(data,dict) and str(data.get('code')) in codes:
            return 'platform_block'
def stop_sends(reason):
    global refusal_reason
    with send_lock:
        refusal_reason=refusal_reason or reason
        return refusal_reason
async def guarded_send(self,request,*args,**kwargs):
    scoped=is_scoped(request)
    kwargs['follow_redirects']=False
    if scoped:
        while wait:=try_reserve(request):
            await asyncio.sleep(wait)
    response=await original_async_send(self,request,*args,**kwargs)
    if scoped and (reason:=refusal(response)):
        reason=stop_sends(reason)
        await response.aclose()
        raise StopCollection(reason)
    return response
def guarded_sync_send(self,request,*args,**kwargs):
    scoped=is_scoped(request)
    kwargs['follow_redirects']=False
    if scoped:
        while wait:=try_reserve(request):
            time.sleep(wait)
    response=original_sync_send(self,request,*args,**kwargs)
    if scoped and (reason:=refusal(response)):
        reason=stop_sends(reason)
        response.close()
        raise StopCollection(reason)
    return response
httpx.AsyncClient.send=guarded_send
httpx.Client.send=guarded_sync_send
config.ENABLE_CDP_MODE=False
config.CDP_CONNECT_EXISTING=False
config.ENABLE_GET_WORDCLOUD=False
config.SAVE_LOGIN_STATE=True
config.BILI_SEARCH_MODE='normal'
config.CRAWLER_MAX_SLEEP_SEC=max(2,config.CRAWLER_MAX_SLEEP_SEC)
if opts['platform']=='wb' and (opts.get('search_posts_cap') or opts['mode']=='creator'):
    config.ENABLE_WEIBO_FULL_TEXT=False
if opts['platform']=='dy' and not opts.get('manual_login'):
    from functools import wraps
    from pathlib import Path
    import re
    try:
        import store.douyin as douyin_store
        from media_platform.douyin.core import DouYinCrawler
        from media_platform.douyin.media import extract_video_urls
    except ImportError:
        # External adapters can predate this optional detail observation.
        douyin_store=None

    def douyin_playback(post):
        video=post.get('video')
        control=post.get('video_control') or (video.get('control') if isinstance(video,dict) else None)
        download=control.get('download') if isinstance(control,dict) else None
        if download is False or type(download) is int and download==0:
            return 'prohibited'
        urls=extract_video_urls(post) if isinstance(video,dict) else []
        if any(isinstance(url,str) and url.startswith(('https://','http://')) for url in urls):
            return 'direct'
        if any(isinstance(url,str) and url.startswith('blob:') for url in urls):
            return 'mse_blob'
        return None

    def write_playback(ident,state):
        if re.fullmatch(r'[0-9]{1,24}',ident) and state:
            with (Path(config.SAVE_DATA_PATH)/'douyin-playback.jsonl').open('a',encoding='utf-8') as out:
                out.write(json.dumps([ident,state])+'\n')

    if douyin_store is not None and hasattr(DouYinCrawler,'download_media'):
        original_dy_update=douyin_store.update_douyin_aweme
        @wraps(original_dy_update)
        async def record_dy_playback(aweme_item):
            state=douyin_playback(aweme_item)
            write_playback(str(aweme_item.get('aweme_id','')),state)
            return await original_dy_update(aweme_item)
        douyin_store.update_douyin_aweme=record_dy_playback

        original_dy_download=DouYinCrawler.download_media
        @wraps(original_dy_download)
        async def respect_dy_download_setting(self,aweme_item):
            state=douyin_playback(aweme_item)
            ident=str(aweme_item.get('aweme_id',''))
            if state is None and opts['mode']=='detail' and re.fullmatch(r'[0-9]{1,24}',ident):
                # Read a player only if the adapter already opened the exact detail page.
                # Do not open pages or make further requests to classify playback.
                for page in getattr(getattr(self,'browser_context',None),'pages',()):
                    if page.url.split('?',1)[0].rstrip('/')!='https://www.douyin.com/video/'+ident:
                        continue
                    try:
                        playing=await page.locator('video').evaluate(
                            "(video) => video.currentSrc.startsWith('blob:')",timeout=750)
                    except Exception:
                        break
                    if playing:
                        state='mse_blob'
                        write_playback(ident,state)
                    break
            if state not in ('prohibited','mse_blob'):
                return await original_dy_download(self,aweme_item)
        DouYinCrawler.download_media=respect_dy_download_setting
if opts.get('manual_login') or opts.get('stop_for_login'):
    from importlib import import_module
    module,crawler,login={
        'bili':('bilibili','BilibiliCrawler','BilibiliLogin'),
        'xhs':('xhs','XiaoHongShuCrawler','XiaoHongShuLogin'),
        'dy':('douyin','DouYinCrawler','DouYinLogin'),
        'ks':('kuaishou','KuaishouCrawler','KuaishouLogin'),
        'wb':('weibo','WeiboCrawler','WeiboLogin'),
        'tieba':('tieba','TieBaCrawler','BaiduTieBaLogin'),
        'zhihu':('zhihu','ZhihuCrawler','ZhiHuLogin'),
    }[opts['platform']]
    if opts.get('manual_login'):
        login_mod=import_module('media_platform.'+module+'.login')
        login_cls=getattr(login_mod,login)
        original_begin=login_cls.begin
        entered_login=False
        def login_stage(stage):
            print('MEDIA_WATCH_LOGIN:'+stage,file=sys.stderr,flush=True)
        async def begin_login(self,*args,**kwargs):
            global entered_login
            entered_login=True
            login_stage('login_page')
            result=await original_begin(self,*args,**kwargs)
            login_stage('checking_session')
            return result
        login_cls.begin=begin_login
        if opts['platform']=='dy' and hasattr(login_cls,'check_page_display_slider'):
            async def require_manual_verification(self,*args,**kwargs):
                if opts.get('headless_login'):
                    raise StopCollection('login_interaction_required')
                await self.context_page.locator('#captcha-verify-image').wait_for(state='hidden',timeout=0)
            login_cls.check_page_display_slider=require_manual_verification
        if hasattr(getattr(login_mod,'utils',None),'show_qrcode'):
            # Upstream's external image viewer may write a temporary QR file
            # and assumes a Unix viewer. The normal site remains on screen.
            def show_local_qr(value):
                login_stage('qr_found')
                if not opts.get('web_qr') or not isinstance(value,str) or len(value)>300000:
                    return
                import base64
                from io import BytesIO
                from PIL import Image, ImageOps
                try:
                    raw=base64.b64decode(value.rsplit(',',1)[-1],validate=True)
                    with Image.open(BytesIO(raw)) as img:
                        if img.width>1024 or img.height>1024:
                            return
                        img=ImageOps.expand(img.convert('RGB'),border=12,fill='white')
                        with BytesIO() as out:
                            img.save(out,format='PNG')
                            png=base64.b64encode(out.getvalue())
                        if len(png)<=60000:
                            sys.stderr.write('MEDIA_WATCH_QR:'+png.decode('ascii')+'\n')
                            sys.stderr.flush()
                except (OSError,ValueError):
                    return
            login_mod.utils.show_qrcode=show_local_qr
        def watch_qr_lookup(original):
            async def observe_qrcode(*args,**kwargs):
                from playwright.async_api import TimeoutError as BrowserTimeout
                try:
                    qr=await original(*args,**kwargs)
                except BrowserTimeout:
                    login_stage('qr_not_found')
                    raise
                login_stage('qr_found' if qr else 'qr_not_found')
                return qr
            return observe_qrcode
        for name in ('find_login_qrcode','find_qrcode_img_from_canvas'):
            lookup=getattr(getattr(login_mod,'utils',None),name,None)
            if lookup:
                setattr(login_mod.utils,name,watch_qr_lookup(lookup))
        if opts['platform']=='tieba':
            async def tieba_qr(page):
                import base64
                from urllib.parse import urlsplit
                from playwright.async_api import Error as BrowserError
                deadline=asyncio.get_running_loop().time()+6
                while asyncio.get_running_loop().time()<deadline:
                    frames=[frame for frame in page.frames
                        if urlsplit(frame.url).scheme=='https'
                        and urlsplit(frame.url).hostname in ('tieba.baidu.com','passport.baidu.com')]
                    for frame in frames:
                        for candidate in ('img.tang-pass-qrcode-img', '[id^="TANGRAM__"].tang-pass-qrcode img',
                                          '.tang-pass-qrcode-img canvas', '.tang-pass-qrcode canvas'):
                            try:
                                qr=frame.locator(candidate).first
                                if await qr.is_visible():
                                    png=await qr.screenshot(timeout=700,animations='disabled')
                                    return base64.b64encode(png).decode('ascii')
                            except BrowserError:
                                continue
                    await asyncio.sleep(0.2)
                return None
            async def login_tieba(self):
                from playwright.async_api import Error as BrowserError
                page=self.context_page
                qr=await tieba_qr(page)
                if not qr:
                    try:
                        await page.locator('li.u_login').first.click(timeout=2000)
                    except BrowserError:
                        pass
                    qr=await tieba_qr(page)
                if qr:
                    show_local_qr(qr)
                else:
                    login_stage('qr_not_found')
                    if opts.get('headless_login'):
                        raise StopCollection('login_interaction_required')
                await self.check_login_state()
                await asyncio.sleep(5)
            login_cls.login_by_qrcode=login_tieba
        async def finish_login(self,*args,**kwargs):
            if entered_login:
                client=getattr(self,{'bili':'bili','xhs':'xhs','dy':'dy','ks':'ks','wb':'wb',
                                     'tieba':'tieba','zhihu':'zhihu'}[opts['platform']]+'_client')
                args={'browser_context':self.browser_context} if opts['platform'] in ('dy','tieba') else {}
                if not await client.pong(**args):
                    raise StopCollection('login_session_unverified')
            login_stage('verified')
            raise StopCollection('login_complete')
        setattr(getattr(import_module('media_platform.'+module+'.core'),crawler),'search',finish_login)
    else:
        async def handoff_login(self,*args,**kwargs):
            raise StopCollection('login_required')
        setattr(getattr(import_module('media_platform.'+module+'.login'),login),'begin',handoff_login)
if opts.get('discovery_page'):
    from functools import wraps
    from html import unescape
    from pathlib import Path
    import re
    from media_platform.bilibili.client import BilibiliClient
    from media_platform.bilibili.field import SearchOrderType
    from tools.user_hash import anonymize_user_id, mask_nickname
    original_search=BilibiliClient.search_video_by_keyword
    def clean(value, cap):
        return unescape(re.sub(r'</?em\b[^>]*>', '', value))[:cap] if isinstance(value,str) else ''
    @wraps(original_search)
    async def discovery(self,keyword,**kwargs):
        page=opts['discovery_page']
        kwargs['page']=page
        kwargs['order']=SearchOrderType.LAST_PUBLISH if opts['latest'] else SearchOrderType.DEFAULT
        result=await original_search(self,keyword,**kwargs)
        if not isinstance(result,dict):
            raise ValueError('unexpected Bilibili search response')
        rows=result.get('result')
        if rows is None and (result.get('numResults')==0 or
                             type(result.get('numPages')) is int and 0<=result['numPages']<page):
            rows=[]
        if not isinstance(rows,list):
            raise ValueError('unverified Bilibili search response')
        candidates={}
        for row in rows[:20]:
            if not isinstance(row,dict) or row.get('type','video')!='video':
                continue
            aid=str(row.get('aid',''))
            if not re.fullmatch(r'[1-9][0-9]{0,19}',aid):
                continue
            p={'video_id':aid,'video_type':'video','title':clean(row.get('title'),1000),
               'desc':clean(row.get('description'),4000),'source_keyword':keyword}
            if re.fullmatch(r'BV[0-9A-Za-z]{2,20}',str(row.get('bvid',''))):
                p['bvid']=row['bvid']
            if str(row.get('mid','')).isdigit() and int(row['mid'])>0:
                p['creator_hash']=anonymize_user_id(row['mid'])
            if row.get('author') and isinstance(row['author'],str):
                p['nickname']=mask_nickname(row['author'])[:200]
            pic=row.get('pic')
            if isinstance(pic,str) and (pic.startswith(('https://','http://','//'))):
                p['video_cover_url']=('https:'+pic if pic.startswith('//') else pic)[:2048]
            for src,dest in [('pubdate','pubdate'),('duration','duration'),('play','video_play_count'),
                             ('video_review','video_danmaku'),('favorites','video_favorite_count'),('tag','tags')]:
                v=row.get(src)
                if type(v) is int or isinstance(v,str) and len(v)<=500:
                    p[dest]=v
            candidates.setdefault(aid,p)
        path=Path(config.SAVE_DATA_PATH)/'bili-discovery.json'
        tmp=path.with_suffix('.tmp')
        pages=result.get('numPages')
        tmp.write_text(json.dumps({'rows':list(candidates.values()),'seen':len(rows),
                                   'has_more':page<pages if type(pages) is int and pages>=0 else None}),encoding='utf-8')
        tmp.replace(path)
        raise StopCollection('discovery_complete')
    BilibiliClient.search_video_by_keyword=discovery
elif opts.get('search_posts_cap'):
    from importlib import import_module
    from functools import wraps
    platform=opts['platform']
    module,cls,method,key={
        'bili':('bilibili','BilibiliClient','search_video_by_keyword','result'),
        'xhs':('xhs','XiaoHongShuClient','get_note_by_keyword','items'),
        'dy':('douyin','DouYinClient','search_info_by_keyword','data'),
        'ks':('kuaishou','KuaiShouClient','search_info_by_keyword_v2','feeds'),
        'wb':('weibo','WeiboClient','get_note_by_keyword','cards'),
        'tieba':('tieba','BaiduTieBaClient','get_notes_by_keyword',None),
        'zhihu':('zhihu','ZhiHuClient','get_note_by_keyword',None),
    }[platform]
    client=getattr(import_module('media_platform.'+module+'.client'),cls)
    original=getattr(client,method)
    @wraps(original)
    async def bounded_search(self,*args,**kwargs):
        if platform=='bili' and opts['latest']:
            from media_platform.bilibili.field import SearchOrderType
            kwargs['order']=SearchOrderType.LAST_PUBLISH
        result=await original(self,*args,**kwargs)
        size=opts['search_posts_cap']
        if key is None and isinstance(result,list):
            return result[:size]
        if isinstance(result,dict) and isinstance(result.get(key),list):
            rows=result[key]
            if platform=='wb':
                # Grouped results are flattened by the upstream crawler after this call.
                cards=[]
                for row in rows:
                    if not isinstance(row,dict):
                        continue
                    group=row.get('card_group')
                    cards.extend(group if isinstance(group,list) else [row])
                rows=[row for row in cards if isinstance(row,dict) and isinstance(row.get('mblog'),dict)]
            if platform=='xhs':
                rows=[row for row in rows if isinstance(row,dict) and row.get('model_type') not in ('rec_query','hot_query')]
                # MC's search loop skips even nonempty final pages when has_more=false.
                # Here the CLI bounds the entire run to one page.
                return {**result,key:rows[:size], 'has_more':bool(rows)}
            return {**result,key:rows[:size]}
        return result
    setattr(client,method,bounded_search)
search_detail_budget_hit=False
if opts['mode']=='search' and opts['platform']=='bili' and not opts.get('discovery_page'):
    from media_platform.bilibili.core import BilibiliCrawler
    original_search_detail=BilibiliCrawler.get_video_info_task
    async def keep_completed_search_details(self,*args,**kwargs):
        global search_detail_budget_hit
        try:
            return await original_search_detail(self,*args,**kwargs)
        except StopCollection as stop:
            if str(stop)!='http_budget':
                raise
            # MC writes only after gather finishes. Skip items we could not
            # fetch without allowing another network send or discarding the others.
            search_detail_budget_hit=True
            return None
    BilibiliCrawler.get_video_info_task=keep_completed_search_details
if opts.get('publish_days'):
    config.PUBLISH_TIME_TYPE=opts['publish_days']
if opts.get('latest'):
    config.SORT_TYPE='time_descending'
    config.WEIBO_SEARCH_TYPE='real_time'
if opts.get('bili_numeric_detail'):
    from types import SimpleNamespace
    from media_platform.bilibili import core
    original_parse=core.parse_video_info_from_url
    original_info=core.BilibiliCrawler.get_video_info_task
    def parse_detail(selector):
        return SimpleNamespace(video_id=selector) if selector.isdigit() else original_parse(selector)
    async def info_by_id(self,aid,bvid,semaphore):
        if bvid.isdigit():
            aid,bvid=int(bvid),''
        return await original_info(self,aid,bvid,semaphore)
    core.parse_video_info_from_url=parse_detail
    core.BilibiliCrawler.get_video_info_task=info_by_id
if opts['platform']=='bili' and opts['media']:
    from pathlib import Path
    from media_platform.bilibili.core import BilibiliCrawler
    original_download=BilibiliCrawler._download_media
    async def download_with_alias(self,video_item,semaphore):
        view=video_item.get('View') or {}
        if view.get('aid') and view.get('bvid'):
            with (Path(config.SAVE_DATA_PATH)/'bili_media_aliases.jsonl').open('a') as log:
                log.write(json.dumps([str(view['aid']),str(view['bvid'])])+'\n')
        if opts.get('audio_only_bili'):
            from urllib.parse import urlsplit
            from media_platform.bilibili import media as bili_media
            def skip(reason):
                print('MEDIA_WATCH_MEDIA_SKIP:'+reason,file=sys.stderr,flush=True)
            aid,cid=view.get('aid'),view.get('cid')
            native=str(view.get('bvid') or aid or '')
            if not aid or not cid or not native.isalnum() or not native.isascii():
                skip('audio_source_unavailable')
                return
            parts=view.get('pages') or []
            duration=next((p.get('duration') for p in parts if p.get('cid')==cid),None)
            if duration is None:
                duration=view.get('duration')
            if isinstance(duration,(int,float)) and duration>opts['audio_item_seconds']:
                skip('item_duration_limit')
                return
            play=await self.get_video_play_url_task(aid,cid,semaphore,fnval=bili_media.DASH_FNVAL)
            stream=bili_media.pick_audio_stream(play or {})
            url=(stream or {}).get('baseUrl') or (stream or {}).get('base_url')
            if not isinstance(url,str):
                skip('native_audio_stream_unavailable')
                return
            try:
                dest=urlsplit(url)
                allowed=(dest.scheme=='https' and dest.username is None and dest.port in (443,None)
                         and any((dest.hostname or '').endswith('.'+domain) for domain in ('bilivideo.com','bilivideo.cn')))
            except ValueError:
                allowed=False
            if not allowed:
                skip('unrecognized_audio_host')
                return
            root=Path(config.SAVE_DATA_PATH)/'bili'/'media'/native
            root.mkdir(parents=True,exist_ok=True)
            staging=root/'audio.partial'
            limit=opts['audio_item_bytes']
            try:
                async with httpx.AsyncClient(timeout=20,follow_redirects=False,trust_env=False) as client:
                    async with client.stream('GET',url,headers={'Referer':'https://www.bilibili.com/'},
                                             extensions={'media_watch_audio':True}) as response:
                        size=response.headers.get('Content-Length','')
                        if response.status_code!=200:
                            skip('audio_download_failed')
                            return
                        if size.isdecimal() and int(size)>limit:
                            skip('item_byte_limit')
                            return
                        written=0
                        with staging.open('xb') as out:
                            async for block in response.aiter_raw(65536):
                                written+=len(block)
                                if written>limit:
                                    skip('item_byte_limit')
                                    return
                                out.write(block)
                        if written and (not size.isdecimal() or written==int(size)):
                            staging.replace(root/'audio.m4a')
                        else:
                            skip('audio_download_incomplete')
            except (OSError,httpx.HTTPError):
                skip('audio_download_failed')
                return
            finally:
                staging.unlink(missing_ok=True)
            return
        return await original_download(self,video_item,semaphore)
    BilibiliCrawler._download_media=download_with_alias
if opts['platform']=='zhihu' and opts['comments']:
    import inspect
    from media_platform.zhihu.client import ZhiHuClient
    def first_comment_page(fetch):
        signature=inspect.signature(fetch)
        async def bounded(self, *args, **kwargs):
            if signature.bind(self,*args,**kwargs).arguments.get('offset'):
                return {}
            result=await fetch(self,*args,**kwargs)
            if not result:
                return result
            data=result.get('data') or []
            return {**result,'data':data[:opts['comments']],
                    'paging':{**result.get('paging',{}),'is_end':True}}
        return bounded
    ZhiHuClient.get_root_comments=first_comment_page(ZhiHuClient.get_root_comments)
    ZhiHuClient.get_child_comments=first_comment_page(ZhiHuClient.get_child_comments)
if opts['mode']=='creator' and opts['platform']=='bili':
    from media_platform.bilibili.client import BilibiliClient
    fetch=BilibiliClient.get_creator_videos
    async def first_page(self, creator_id, page, page_size):
        if page!=1:
            raise RuntimeError('creator paging limit')
        size=min(page_size,opts['posts'])
        response=await fetch(self,creator_id,1,size)
        count=min(int(response['page']['count']),size)
        return {**response, 'page':{**response['page'],'count':count},
                'list':{**response['list'],'vlist':response['list']['vlist'][:size]}}
    BilibiliClient.get_creator_videos=first_page
    config.CREATOR_MODE=True
elif opts['mode']=='creator':
    from functools import wraps
    from importlib import import_module
    platform=opts['platform']
    # One native creator listing page per scheduled refresh. Preserve existing callbacks
    # and their normal authorization; do not traverse previous history automatically.
    module,cls,method,key,empty={
        'tieba':('tieba','BaiduTieBaClient','get_notes_by_creator_portrait',None,{}),
        'wb':('weibo','WeiboClient','get_notes_by_creator','cards',{'cards':[],'cardlistInfo':{'total':0}}),
        'zhihu':('zhihu','ZhiHuClient','get_creator_answers','data',{'data':[],'paging':{'is_end':True}}),
        'dy':('douyin','DouYinClient','get_user_aweme_posts','aweme_list',{'aweme_list':[],'has_more':0}),
        'xhs':('xhs','XiaoHongShuClient','get_notes_by_creator','notes',{'notes':[],'has_more':False}),
        'ks':('kuaishou','KuaiShouClient','get_video_by_creater_v2','feeds',{'result':1,'feeds':[],'pcursor':'no_more'}),
    }[platform]
    client=getattr(import_module('media_platform.'+module+'.client'),cls)
    creator_fetch=getattr(client,method)
    fetched=False
    @wraps(creator_fetch)
    async def single_creator_page(self,*args,**kwargs):
        global fetched
        if fetched:
            return empty
        fetched=True
        payload=await creator_fetch(self,*args,**kwargs)
        if not isinstance(payload,dict) or not isinstance(payload.get(key),list):
            return payload
        rows=payload[key]
        if platform=='wb':
            rows=[row for row in rows if isinstance(row,dict) and row.get('card_type')==9]
            payload={**payload,'cardlistInfo':{**(payload.get('cardlistInfo') or {}),'total':min(10,len(rows))}}
        elif platform=='zhihu':
            payload={**payload,'paging':{**(payload.get('paging') or {}),'is_end':True}}
        elif platform in ('dy','xhs'):
            payload={**payload,'has_more':0}
        elif platform=='ks':
            payload={**payload,'pcursor':'no_more'}
        return {**payload,key:rows[:opts['posts']]}
    setattr(client,method,single_creator_page)
    if platform=='zhihu':
        # This MC snapshot has no Zhihu --creator_id override.
        config.ZHIHU_CREATOR_URL_LIST=[sys.argv[sys.argv.index('--creator_id')+1]]
try:
    runpy.run_path('main.py',run_name='__main__')
    if search_detail_budget_hit:
        raise StopCollection('http_budget')
except StopCollection as stop:
    if str(stop)!='discovery_complete':
        print('MEDIA_WATCH_STOP:'+str(stop),file=sys.stderr,flush=True)
        if str(stop)!='login_complete':
            sys.exit(92)
finally:
    flush_count()
"""


def command(cfg,target,out,*,manual_login=False,headless_login=False,search_page=1,hide_selector=False):
    selector={"search":"--keywords","detail":"--specified_id","creator":"--creator_id"}[target.mode]
    posts=min(target.posts,LIVE_POSTS_CAP) if target.mode=="search" and target.platform=="bili" else target.posts
    def boolarg(x):
        return "true" if x else "false"
    return [
        cfg.python,"-c",BOOT,"--platform",target.platform,"--type",target.mode,selector,'ephemeral' if hide_selector else target.selector,
        "--headless",boolarg(not manual_login or headless_login),"--lt","qrcode","--enable_ip_proxy","false","--max_concurrency_num","1","--start",str(search_page),
        "--crawler_max_notes_count",str(posts),"--get_comment",boolarg(target.comments),
        "--get_sub_comment",boolarg(target.replies),"--max_comments_count_singlenotes",str(max(target.comments,1)),
        "--get_media",boolarg(target.media),"--save_data_option","jsonl","--save_data_path",str(out),
    ]


def jsonl(root,mode,kind):
    result=[]
    size=0
    for path in sorted(root.glob(f"{mode}_{kind}_*.jsonl")):
        with path.open("rb") as f:
            raw=f.read(MAX_EXPORT-size+1)
        size+=len(raw)
        if size>MAX_EXPORT:
            raise ValueError("export exceeds bounded reader")
        result.extend(json.loads(line) for line in raw.splitlines() if line.strip())
    return result


def resolve_export_root(out,platform):
    return out/MC_EXPORT_PLATFORM.get(platform,platform)/"jsonl"


def export_probe(out,platform,mode):
    root=resolve_export_root(out,platform)
    found=[]
    if root.is_dir() and not root.is_symlink():
        found=[p.relative_to(out).as_posix() for p in sorted(root.glob(f"{mode}_*.jsonl"))
               if p.is_file() and not p.is_symlink()][:30]
    return {"expected":(root.relative_to(out)/f"{mode}_contents_*.jsonl").as_posix(),
            "found":found,"scope":"temporary_export_filenames"}


def collect(store,cfg,name,*,background=False):
    if name not in cfg.targets:
        return {"status":"unknown_target"}
    return _collect(store,cfg,name,cfg.targets[name],candidate_limit=0,background=background)

def creator_sample(store,cfg,platform,selector,*,background=True):
    if platform not in cfg.live_search_platforms:
        return {"status":"platform_not_enabled","reason":"creator_platform_not_enabled"}
    count=5 if platform in {"xhs","dy","ks"} else 10
    return _collect(store,cfg,None,Target(platform=platform,mode="creator",selector=selector,posts=count),
                    candidate_limit=count,background=background)

def known_post(store,cfg,platform,link,comments,replies,media):
    if platform not in cfg.detail_platforms:
        return {"status":"platform_not_enabled","enabled_platforms":cfg.detail_platforms}
    if platform=='xhs':
        selector=xhs_note_url(link)
        if not selector:
            return {'status':'unsupported','reason':'xhs_direct_note_url_with_access_parameters_required'}
        try:
            target=Target(platform='xhs',mode='detail',selector=selector,posts=1,comments=comments,replies=replies,media=media)
        except ValidationError:
            return {'status':'unsupported','reason':'detail_options_not_supported'}
        return _collect(store,cfg,None,target,candidate_limit=1)
    parsed=urlsplit(link)
    path=parsed.path.rstrip("/")
    host=parsed.hostname or ""
    rules={
        "bili":r"/video/(BV[a-zA-Z0-9]{8,14}|av[0-9]{1,20})",
        "dy":r"/(?:video|note)/[0-9]{1,25}",
        "ks":r"/short-video/[A-Za-z0-9_-]{3,100}",
        "wb":r"/detail/[0-9]{1,20}",
        "tieba":r"/p/[0-9]{1,20}",
        "zhihu":r"/question/[0-9]{1,20}/answer/[0-9]{1,20}|/p/[0-9]{1,20}|/zvideo/[0-9]{1,20}",
    }
    if (parsed.scheme!="https" or parsed.netloc!=host or not any(host==d or host.endswith("."+d) for d in DIRECT_DOMAINS[platform])
            or not re.fullmatch(rules[platform],path)):
        return {"status":"unsupported","reason":"canonical_public_post_url_required"}
    clean=f"https://{host}{path}"
    if platform=="bili":
        selector=path.split("/")[-1]
    elif platform in {"ks","dy","tieba","wb"}:
        selector=path.split("/")[-1]
    else:
        selector=clean
    try:
        target=Target(platform=platform,mode="detail",selector=selector,posts=1,
                      comments=comments,replies=replies,media=media)
    except ValidationError:
        return {"status":"unsupported","reason":"detail_options_not_supported"}
    return _collect(store,cfg,None,target,candidate_limit=1)


def login(store,cfg,platform,*,observer=None,cancel=None):
    if platform not in cfg.live_search_platforms and platform not in cfg.detail_platforms and not any(
            t.platform==platform for t in cfg.targets.values()):
        return {"status":"platform_not_enabled","platform":platform}
    # QR images are returned through the observer. Only the window mode needs
    # access to a graphical desktop. Both modes use the same profile and guards.
    if observer is None and not compat.desktop_available():
        return {"status":"failed","reason":"no_desktop_session","next_action":"sign_in_to_a_desktop_session",
                "platform":platform}
    target=Target(platform=platform,mode="search",selector="login",posts=1)
    return {"platform":platform,**_collect(store,cfg,None,target,candidate_limit=0,manual_login=True,observer=observer,cancel=cancel)}


def live_search(store,cfg,platform,query,limit,latest,publish_days,page=1,*,background=False):
    query=query.strip()
    order=("latest" if (latest and platform in NATIVE_LATEST) or platform=="tieba" else "platform_default")
    context={"platform":platform,"query":query,"scope":"live_platform_sample","sorted_by":order,
             "fresh_window":{"publish_days":publish_days},
             **({"phase":"discovery","page":page} if platform in PAGE_SEARCH else {})}
    if platform not in cfg.live_search_platforms:
        return {**context,"status":"platform_not_enabled",
                "enabled_platforms":cfg.live_search_platforms,"items":[]}
    if not query or query.startswith("-") or "," in query or any(ord(c)<32 for c in query):
        return {**context,"status":"invalid_query","reason":"supply one non-empty phrase without commas or control characters","items":[]}
    if latest and platform not in NATIVE_LATEST:
        return {**context,"status":"unsupported_filter","reason":"native latest is enabled for Bilibili/XHS/Weibo/Tieba only",
                "not_covered":["time_order_unsupported"],"items":[]}
    if not 1<=page<=5 or (page!=1 and platform not in PAGE_SEARCH):
        return {**context,"status":"unsupported_filter","reason":"page selection is available for Bilibili/Weibo/Tieba/Zhihu only (1–5)","items":[]}
    if publish_days is not None and platform!="dy":
        return {**context,"status":"unsupported_filter","reason":"publish_days is supported on Douyin only","items":[]}
    target=Target(platform=platform,mode="search",selector=query,posts=1,latest=latest,publish_days=publish_days)
    result=_collect(store,cfg,None,target,candidate_limit=limit,interactive_search=True,background=background,
                    discovery_page=page if platform=="bili" else None,search_page=page if platform!="bili" else 1)
    if not latest and platform=="bili":
        context["sorted_by"]="relevance"
    return {**result,**context,"items":result.get("items",[])}


def xhs_search_evidence(store,cfg,query,comments,media,*,background=False):
    """Read one bounded search sample while MC still holds each note's token."""
    query=query.strip()
    if 'xhs' not in cfg.live_search_platforms:
        return {'status':'platform_not_enabled','platform':'xhs','items':[]}
    if not query or query.startswith('-') or ',' in query or any(ord(c)<32 for c in query):
        return {'status':'invalid_query','items':[]}
    target=Target(platform='xhs',mode='search',selector=query,posts=5,comments=comments,replies=False,media=media)
    result=_collect(store,cfg,None,target,candidate_limit=5,interactive_search=True,background=background)
    return {**result,'platform':'xhs','query':query,'scope':'search_sample_with_evidence',
            'selection':'first_up_to_five_search_results','items':result.get('items',[]),
            'not_covered':list(dict.fromkeys(result.get('not_covered',[])+['all_comments','comment_replies',
                                                                            'video_speech']))}


def fetch_detail(store,cfg,item_ref,comments,replies,media,*,background=False):
    item=store.item(item_ref,None)
    if item["status"]!="ok":
        return {"status":item["status"],"item_ref":item_ref}
    platform=item["source"].removeprefix("mediacrawler-")
    if item["source"]!="mediacrawler-"+platform or platform not in cfg.detail_platforms:
        return {"status":"platform_not_enabled","enabled_platforms":cfg.detail_platforms}
    if platform=='xhs':
        return {'status':'unsupported','reason':'xhs_access_parameters_not_retained_use_collect_known_post', 'item_ref':item_ref}
    if replies and not comments:
        return {"status":"invalid_options","reason":"replies_require_comments"}
    if media and platform in {"tieba","zhihu"}:
        return {"status":"unsupported_media","platform":platform}
    selector=item["url"] if platform=="zhihu" else item["native_id"]
    try:
        target=Target(platform=platform,mode="detail",selector=selector,posts=1,
                      comments=comments,replies=replies,media=media)
    except ValidationError:
        return {"status":"unsupported_item_selector"}
    result=_collect(store,cfg,None,target,candidate_limit=0,detail_ref=item_ref,background=background)
    if result.get("posts_observed"):
        result["item"]=store.item(item_ref,None)
        if media:
            kinds=result.get("media",{}).get("file_kinds",{})
            result["media_state"]=("video_retained" if kinds.get("video") else
                                   "audio_retained" if cfg.media and kinds.get("audio") else
                                   "other_assets_retained_no_video_this_run" if kinds else
                                   "no_downloaded_file_this_run")
    return {**result,"item_ref":item_ref}


def _collect(store,cfg,name,t,*,candidate_limit,background=False,interactive_search=False,detail_ref=None,
             discovery_page=None,manual_login=False,search_page=1,observer=None,cancel=None):
    source="mediacrawler-"+t.platform
    if not (Path(cfg.checkout)/"main.py").is_file() or not Path(cfg.python).is_file():
        return {"status":"not_configured","reason":"MediaCrawler checkout or Python environment not found"}
    if compat.WINDOWS:
        env = compat.collector_environment()
        missing = [name for name in ("USERNAME", "PATHEXT") if not env.get(name)]
        if missing:
            return {"status":"failed", "reason":"crawler_setup_failed", "failure_kind":"local_setup",
                    "setup_error_hint":"windows_collector_environment_missing", "variables":missing,
                    "next_action":"restore_windows_user_environment_and_restart"}
    selected=cfg.media.selected(t.platform) if cfg.media else set()
    audio_only_bili=t.media and t.mode=="detail" and t.platform=="bili" and "audio" in selected and "video" not in selected
    # Reserve budget atomically across all platform workers, but release the
    # state mutex during the network run. A profile and a global slot stay leased.
    try:
        with run_locks(cfg.checkout,t.platform) as lock_fds:
            profile = login_status(cfg, t.platform)
            if profile == "profile_unsafe":
                return {"status":"failed", "reason":"profile_unsafe", "next_action":"check_profile_path_and_permissions"}
            if profile == "profile_incompatible":
                isolate_incompatible_profile(cfg,t.platform)
                return {"status":"login_required", "reason":"relogin_required", "failure_kind":"login_required",
                        "next_action":"complete_platform_login", "manual_login_required":True,
                        "profile_isolated":True}
            if profile == "profile_missing" and (cfg.require_saved_login or audio_only_bili) and not manual_login:
                return {"status":"login_required","reason":"saved_browser_profile_missing","failure_kind":"login_required",
                        "next_action":"complete_platform_login","manual_login_required":True}
            cleanup_stale_exports(store)
            with locked_state(cfg.checkout) as (state,save):
                current=time.time()
                ticket=state.followups.get(t.platform,{})
                followup=bool(t.platform!="bili" and detail_ref and ticket.get("expires",0)>current
                              and detail_ref in ticket.get("refs",[]))
                stopped=state.check(t.platform,current,cfg.limits,background=background,followup=followup,
                                    manual_login=manual_login)
                if stopped:
                    return stopped
                if followup or ticket.get("expires",0)<=current:
                    state.followups.pop(t.platform,None)
                recent,gap=state.pace(t.platform,current,cfg.limits)
                entry=RunLog(platform=t.platform,mode=t.mode,phase="login" if manual_login else
                             "discovery" if interactive_search else "detail" if t.mode=="detail" else "monitor",
                             started_at_epoch=current,request_budget=cfg.limits.max_httpx_requests_per_run,
                             httpx_charged=cfg.limits.max_httpx_requests_per_run,httpx_count_accuracy="unknown",
                             bili_send_gap_seconds=gap,recent_platform_runs=recent,
                             session_label=cfg.session_labels.get(t.platform))
                state.history=[*state.history[-199:],entry]
                state.attempts.setdefault(t.platform,[]).append(current)
                save()
            result=_run(store,cfg,name,t,source,candidate_limit=candidate_limit,detail_ref=detail_ref,
                        discovery_page=discovery_page,bili_send_gap=gap,lock_fds=lock_fds,manual_login=manual_login,
                        search_page=search_page,observer=observer,cancel=cancel)
            if profile == "profile_missing" and login_status(cfg, t.platform) == "profile_legacy_unverified":
                try:
                    with (profile_path(cfg, t.platform) / ".platform").open("x", encoding="ascii") as marker:
                        marker.write(sys.platform + "\n")
                except OSError:
                    pass
            if profile == "profile_legacy_unverified" and result.get("reason") == "browser_launch_failed":
                result.update(next_action="reset_profile_and_relogin",
                              setup_error_hint="profile_origin_unknown")
            result['session_label']=cfg.session_labels.get(t.platform)
            result['session_scope']='owner_supplied_label_unverified' if result['session_label'] else 'local_profile_unidentified'
            with locked_state(cfg.checkout) as (state,save):
                if t.platform!="bili" and interactive_search and not result.get("reason") and result.get("items"):
                    state.followups[t.platform]={"expires":time.time()+300,
                                                 "refs":[item["item_ref"] for item in result["items"]]}
                state.record_outcome(t.platform,time.time(),cfg.limits,result,manual_login=manual_login)
                state.latest[t.platform]={"checked_at":now(),**{key:result.get(key) for key in (
                    "status","reason","posts_observed","observed_platform_httpx_sends",
                    "observed_platform_httpx_by_group","platform_httpx_budget","httpx_charged","httpx_count_accuracy",
                    "non_httpx_stack","failure_kind","login_stage",
                    "retry_after_seconds","platform_retry_after_seconds","next_action")}}
                entry.finished_at_epoch=time.time()
                entry.status=result["status"]
                for field in ("reason","failure_kind","login_stage","failure_streak","retry_after_seconds",
                              "platform_retry_after_seconds"):
                    setattr(entry,field,result.get(field))
                entry.posts_observed=result.get("posts_observed")
                entry.httpx_sends=result.get("observed_platform_httpx_sends")
                entry.httpx_charged=result.get("httpx_charged",entry.request_budget)
                entry.httpx_count_accuracy=result.get("httpx_count_accuracy","unknown")
                entry.non_httpx_stack=result.get("non_httpx_stack",[])
                entry.httpx_by_group=result.get("observed_platform_httpx_by_group")
                for i,row in enumerate(state.history):
                    if row.platform==t.platform and row.started_at_epoch==current:
                        state.history[i]=entry
                        break
                save()
            if name is not None:
                store.note_collection(name,result)
            return result
    except RunBusy as exc:
        return {"status":"busy","reason":str(exc),"retry_after_seconds":10}
    except BlockingIOError:
        return {"status":"busy","reason":"guard_in_progress","retry_after_seconds":10}
    except (OSError,ValidationError,ValueError):
        return {"status":"guard_unavailable","reason":"could_not_read_or_persist_request_guard"}


def resume_platform(cfg,platform):
    """Local owner action. Resuming never resets the original request budget."""
    with locked_state(cfg.checkout) as (state,save):
        if platform not in state.paused:
            return {"status":"not_paused","platform":platform}
        del state.paused[platform]
        save()
    return {"status":"resumed","platform":platform}


PLATFORM_BLOCK=re.compile(
    rb"CAPTCHA appeared|account security restriction|request blocked|access denied|ForbiddenError|PlatformAccessError"
    rb"|IPBlockError|status_code:\s*(?:401|403|461|471)\b|HTTP(?:/\d(?:\.\d)?)?\s+(?:401|403|461|471)\b"
    rb"|" + "账号也许被风控|安全验证".encode(), re.I)
PLATFORM_RATE_LIMIT=re.compile(
    rb"status_code:\s*429\b|HTTP(?:/\d(?:\.\d+)?)?\s+429\b|Too Many Requests|"
    + "请求过于频繁|访问频繁".encode(),re.I)
LOCAL_SETUP_ERROR=re.compile(
    rb"\bModuleNotFoundError:|\bImportError:|BrowserType\.launch(?:_persistent_context)?: Executable doesn't exist"
    rb"|Looks like Playwright was just installed")
NODE_RUNTIME_ERROR=re.compile(rb"RuntimeUnavailableError:|Could not find an available JavaScript runtime")
BROWSER_LAUNCH_ERROR=re.compile(rb"BrowserType\.launch(?:_persistent_context)?:")
LOGIN_STAGES={
    b"login_page":"login_page",b"qr_found":"qr_found",b"qr_not_found":"qr_not_found",
    b"checking_session":"checking_session",b"verified":"verified",
}


def wait_with_guard(proc,deadline,stderr_log=None,*,observer=None,cancel=None):
    stop_now=Event()
    signals={}

    def scan():
        log_fh=None
        if stderr_log:
            try:
                fd=compat.open_append_private(stderr_log)
                if os.fstat(fd).st_size>262144:
                    os.ftruncate(fd,0)
                log_fh=os.fdopen(fd,"ab")
            except OSError:
                if "fd" in locals():
                    os.close(fd)
        try:
            while line:=proc.stderr.readline(65536):
                line=line.strip()
                if line.startswith(b"MEDIA_WATCH_QR:"):
                    # Credentials only have an in-memory route to the local login UI.
                    if observer and (qr:=re.fullmatch(rb"MEDIA_WATCH_QR:([a-zA-Z0-9+/=]{32,60000})",line)):
                        signals["qr_captured"]=True
                        observer("qr_ready",qr[1].decode("ascii"))
                    continue
                # MC may print entire platform responses, temporary access tokens,
                # cookies or personal content. Persist only bounded control markers;
                # the unmodified line remains available to the in-memory risk scanner.
                safe_log=None
                if re.fullmatch(rb'MEDIA_WATCH_STOP:(?:platform_block|platform_rate_limit:\d{1,12}|http_budget|login_required|login_session_unverified|login_interaction_required|login_complete)',line):
                    safe_log=line
                elif re.fullmatch(rb'MEDIA_WATCH_LOGIN:(?:login_page|qr_found|qr_not_found|checking_session|verified)',line):
                    safe_log=line
                elif re.fullmatch(rb'MEDIA_WATCH_HTTPX_COUNT:\d{1,3}',line):
                    safe_log=line
                elif PLATFORM_BLOCK.search(line):
                    safe_log=b'MEDIA_WATCH_OBSERVED:platform_block'
                elif PLATFORM_RATE_LIMIT.search(line):
                    safe_log=b'MEDIA_WATCH_OBSERVED:platform_rate_limit'
                elif NODE_RUNTIME_ERROR.search(line):
                    safe_log=b'MEDIA_WATCH_OBSERVED:node_runtime_unavailable'
                elif LOCAL_SETUP_ERROR.search(line):
                    safe_log=b'MEDIA_WATCH_OBSERVED:local_setup_error'
                if log_fh and safe_log:
                    try:
                        log_fh.write(time.strftime("[%H:%M:%S] ").encode()+safe_log+b"\n")
                        log_fh.flush()
                    except OSError:
                        try:
                            log_fh.close()
                        except OSError:
                            pass
                        log_fh=None
                if line==b"MEDIA_WATCH_STOP:platform_block" or PLATFORM_BLOCK.search(line):
                    signals["platform_block"]=True
                    stop_now.set()
                elif match:=re.fullmatch(rb"MEDIA_WATCH_STOP:platform_rate_limit:(\d{1,12})",line):
                    signals["platform_retry_after"]=int(match[1])
                    stop_now.set()
                elif PLATFORM_RATE_LIMIT.search(line):
                    signals.setdefault("platform_retry_after",0)
                    stop_now.set()
                elif line==b"MEDIA_WATCH_STOP:http_budget":
                    signals["stop"]="http_budget"
                elif line==b"MEDIA_WATCH_STOP:login_required":
                    signals["stop"]="login_required"
                elif line==b"MEDIA_WATCH_STOP:login_session_unverified":
                    signals["stop"]="login_session_unverified"
                elif line==b"MEDIA_WATCH_STOP:login_interaction_required":
                    signals["stop"]="login_interaction_required"
                elif line==b"MEDIA_WATCH_STOP:login_complete":
                    signals["login_complete"]=True
                elif line.startswith(b"MEDIA_WATCH_LOGIN:"):
                    stage=LOGIN_STAGES.get(line.partition(b":")[2])
                    if stage:
                        signals["login_stage"]=stage
                        if observer:
                            observer(stage,None)
                elif match:=re.fullmatch(rb"MEDIA_WATCH_MEDIA_SKIP:(audio_source_unavailable|item_duration_limit|native_audio_stream_unavailable|unrecognized_audio_host|audio_download_failed|item_byte_limit|audio_download_incomplete)",line):
                    reason=match[1].decode("ascii")
                    skipped=signals.setdefault("media_skips",{})
                    skipped[reason]=skipped.get(reason,0)+1
                elif NODE_RUNTIME_ERROR.search(line):
                    signals["node_runtime_error"]=True
                    signals.setdefault("setup_error_hint", "javascript_runtime_unavailable")
                elif LOCAL_SETUP_ERROR.search(line):
                    signals["local_setup_error"]=True
                    if b"No module named 'pwd'" in line:
                        hint="windows_username_unavailable"
                    elif b"Playwright" in line or b"Executable doesn't exist" in line:
                        hint="playwright_browser_missing"
                    else:
                        hint="python_dependency_unavailable"
                    signals.setdefault("setup_error_hint", hint)
                elif BROWSER_LAUNCH_ERROR.search(line):
                    signals["browser_launch_error"]=True
                    signals.setdefault("setup_error_hint", "chromium_start_failed")
                elif line.startswith(b"MEDIA_WATCH_HTTPX_GROUPS:") and len(line)<=256:
                    try:
                        groups=json.loads(line.partition(b":")[2])
                        if (isinstance(groups,dict) and groups.keys()<=BILI_REQUEST_GROUPS
                                and all(type(n) is int and 0<n<=30 for n in groups.values())):
                            signals["groups"]=groups
                    except (ValueError,UnicodeError):
                        pass
                elif match:=re.fullmatch(rb"MEDIA_WATCH_HTTPX_COUNT:(\d{1,3})\s*",line):
                    signals["requests"]=int(match[1])
                elif match:=re.fullmatch(rb"MEDIA_WATCH_HTTPX_PROGRESS:(\d{1,3})",line):
                    signals["progress"]=max(signals.get("progress",0),int(match[1]))
                elif match:=re.fullmatch(rb"MEDIA_WATCH_STACK:(requests|aiohttp|urllib3|playwright)",line):
                    signals.setdefault("stacks",set()).add(match[1].decode("ascii"))
        except OSError:
            pass
        finally:
            if log_fh:
                try:
                    log_fh.close()
                except OSError:
                    pass

    reader=Thread(target=scan,daemon=True)
    reader.start()
    try:
        expires=time.monotonic()+deadline
        while not stop_now.is_set():
            if cancel is not None and cancel.is_set():
                return "login_cancelled",signals
            remaining=expires-time.monotonic()
            if remaining<=0:
                return "crawler_timeout",signals
            try:
                code=proc.wait(timeout=min(remaining,0.25))
            except subprocess.TimeoutExpired:
                continue
            reader.join(timeout=0.25)
            if not stop_now.is_set():
                fallback=("node_runtime_unavailable" if signals.get("node_runtime_error")
                          else "crawler_setup_failed" if signals.get("local_setup_error")
                          else "browser_launch_failed" if signals.get("browser_launch_error")
                          else "crawler_exit" if code else None)
                return signals.get("stop",fallback),signals
        return ("platform_block_signal" if signals.get("platform_block") else "platform_rate_limit"),signals
    finally:
        compat.terminate_group(proc)
        reader.join(timeout=0.5)
        if not reader.is_alive():
            proc.stderr.close()


STALE_EXPORT_SECONDS=86400


def cleanup_stale_exports(store, cfg=None, *, current=None):
    """Only reclaim old owned exports for which neither parent nor child holds the lease."""
    cutoff=(time.time() if current is None else current)-STALE_EXPORT_SECONDS
    for path in store.path.parent.glob("mc-run-*"):
        if not re.fullmatch(r"mc-run-[a-z0-9_]{8}",path.name):
            continue
        try:
            info=path.lstat()
            if (not compat.owned_private_directory(path,info) or info.st_mtime>=cutoff):
                continue
            with compat.export_lease(path):
                shutil.rmtree(path)
        except OSError:
            continue
    # Retire the old file name used before stderr was restricted to control markers.
    if cfg:
        for platform in DIRECT_DOMAINS:
            path=Path(cfg.checkout)/f".media-watch-{platform}-stderr.log"
            try:
                if not path.is_symlink() and path.is_file() and path.stat().st_mtime<cutoff:
                    with run_locks(cfg.checkout,platform):
                        path.unlink(missing_ok=True)
            except OSError:
                continue


def _normalize_sample(platform, contents, comments=None):
    """Keep valid siblings when one upstream row cannot become stable evidence."""
    id_field=PROFILES[platform][0]
    bad=Counter()
    used=set()
    clean=[]
    comment_rows=defaultdict(list)
    def identity(row,is_comment=False):
        ident=first(row,id_field,*(( "post_id","bvid") if is_comment else ("bvid",) if platform=="bili" else ()))
        if isinstance(ident,bool) or not isinstance(ident,(int,str)) or not str(ident).strip():
            return None
        kind=first(row,"content_type") if platform=="zhihu" else None
        if kind is not None and not isinstance(kind,str):
            return None
        return (kind,str(ident))
    for row in contents:
        key=identity(row) if isinstance(row,dict) else None
        if not key or (platform=="zhihu" and not key[0]):
            bad["post_without_stable_id"]+=1
            continue
        clean.append((key,row))
    unambiguous=Counter(ident for _,ident in {key for key,_ in clean})
    for row in comments or ():
        key=identity(row,True) if isinstance(row,dict) else None
        comment_id=first(row,"comment_id","id") if key else None
        if (not key or isinstance(comment_id,bool) or not isinstance(comment_id,(int,str))
                or not str(comment_id).strip() or (row.get("content",row.get("text")) is None and not row.get("pictures"))):
            bad["comment_without_stable_id_or_content"]+=1
            continue
        comment_rows[key].append(row)
    items=[]
    attached=0
    committed=set()
    for key,row in clean:
        if key in committed:
            bad["duplicate_post_id"]+=1
            continue
        aliases=[key]
        if platform=="bili" and isinstance(row.get("bvid"),str) and row["bvid"]!=key[1]:
            aliases.append((None,row["bvid"]))
        if platform=="zhihu" and unambiguous[key[1]]==1:
            aliases.append((None,key[1]))
        matching=[c for k in aliases for c in comment_rows.get(k,())]
        try:
            item=import_export(platform,[row],matching if comments is not None else None).items[0]
        except (ValueError,TypeError,AttributeError,OverflowError):
            try:
                item=import_export(platform,[row]).items[0]
            except (ValueError,TypeError,AttributeError,OverflowError):
                bad["invalid_post"]+=1
                continue
            if matching:
                bad["invalid_comment_sample"]+=len(matching)
                matching=[]
        committed.add(key)
        items.append(item)
        attached+=len(item.sections.get("comments",[]))
        used.update(aliases)
    bad["unmatched_comment_post"]=sum(len(v) for k,v in comment_rows.items() if k not in used)
    return Batch(source="mediacrawler-"+platform,items=items),{k:v for k,v in bad.items() if v},attached


def _run(store,cfg,name,t,source,*,candidate_limit,detail_ref=None,discovery_page=None,bili_send_gap=None,
         lock_fds=(),manual_login=False,search_page=1,observer=None,cancel=None):
    started_at=now()
    indexed_detail=bool(detail_ref)
    policy=cfg.media
    policy_kinds=policy.selected(t.platform) if policy else None
    audio_only_bili=(t.media and policy_kinds is not None and "audio" in policy_kinds and "video" not in policy_kinds
                     and t.platform=="bili" and t.mode=="detail")
    upstream_media=t.media and (policy_kinds is None or audio_only_bili or "video" in policy_kinds)
    upstream_target=t.model_copy(update={"media":upstream_media})
    # Bili raises the CLI count to its fixed page size. Trim the first
    # response before the upstream schedules any per-result details.
    sample_cap=(0 if discovery_page else SEARCH_SAMPLE_CAPS[t.platform] if candidate_limit and t.mode=="search" else
                min(t.posts,LIVE_POSTS_CAP) if t.platform=="bili" and t.mode=="search" else 0)
    deadline=(max(cfg.deadline_seconds,cfg.bili_media_deadline_seconds)
              if indexed_detail and t.platform=="bili" and t.media else cfg.deadline_seconds)
    if cfg.deadline:
        selected=(cfg.deadline.comments if t.comments else None) or getattr(cfg.deadline,t.mode,None)
        if selected is not None:
            deadline=selected
    headless_login=bool(manual_login and observer is not None and not compat.desktop_available())
    if manual_login:
        deadline=120 if observer else 240
    with TemporaryDirectory(prefix="mc-run-",dir=store.path.parent) as folder, compat.export_lease(folder) as export_fds:
        out=Path(folder)
        env={**compat.collector_environment(),
             "MEDIA_WATCH_UPSTREAM_OPTIONS":json.dumps({**upstream_target.model_dump(exclude={"selector"}),
                                                        "audio_only_bili":audio_only_bili,
                                                        "audio_item_bytes":min(policy.per_item_max_bytes,policy.vault_cap_bytes) if policy else None,
                                                        "audio_item_seconds":policy.per_item_max_seconds if policy else None,
                                                        "search_posts_cap":sample_cap,
                                                        "discovery_page":discovery_page,
                                                        "bili_numeric_detail":indexed_detail and t.platform=="bili" and t.selector.isdigit(),
                                                        "domains":DIRECT_DOMAINS[t.platform],
                                                        "bili_send_interval":bili_send_gap,
                                                        "deadline":deadline,
                                                        "manual_login":manual_login,"web_qr":observer is not None,
                                                        "headless_login":headless_login,
                                                        "stop_for_login":cfg.require_saved_login or audio_only_bili,
                                                        "httpx_cap":cfg.limits.max_httpx_requests_per_run}),
             "PYTHONUNBUFFERED":"1","PYTHONUTF8":"1"}
        proc=None
        failed=None
        signals={}
        hide_selector=t.platform=='xhs' and t.mode in ('detail','creator') and '?' in t.selector
        if hide_selector:
            env['MEDIA_WATCH_EPHEMERAL_SELECTOR']=t.selector
        try:
            if cfg.browser_path:
                env["PLAYWRIGHT_BROWSERS_PATH"]=cfg.browser_path
            proc=compat.launch_collector(
                command(cfg,upstream_target,out,manual_login=manual_login,headless_login=headless_login,
                        search_page=search_page,hide_selector=hide_selector),
                cwd=cfg.checkout,env=env,leases=(*lock_fds,*export_fds))
            failed,signals=wait_with_guard(proc,deadline,
                stderr_log=os.path.join(cfg.checkout,f".media-watch-{t.platform}-guard.log"),
                observer=observer,cancel=cancel)
        except OSError:
            failed="crawler_start_failed"
        report={**({"target":name} if name else {}),"source":source,"mode":t.mode,"status":"partial",
                "scope":"observed_results_only","native_filters":{
                    "latest":t.latest,"publish_days":t.publish_days},
                "not_covered":["full_platform","full_author_history","media_transcription","image_recognition"]}
        report["export_probe"]=export_probe(out,t.platform,t.mode)
        if t.media and policy is not None:
            if "video" not in policy_kinds:
                report["not_covered"].append("media_video_not_retained")
                if "image" in policy_kinds:
                    report["not_covered"].append("native_image_download_not_supported_in_this_mode")
            if not upstream_media:
                report["media_policy_reason"]=("native_audio_download_unavailable" if "audio" in policy_kinds else
                                               "native_image_download_unavailable" if policy_kinds else
                                               "media_retention_disabled")
            if audio_only_bili:
                report["media_scope"]="bili_default_video_part_audio"
        exact="requests" in signals
        requests=signals.get("requests",signals.get("progress"))
        budget=cfg.limits.max_httpx_requests_per_run
        report.update(observed_platform_httpx_sends=requests,platform_httpx_budget=budget,
                      httpx_charged=requests if exact else budget if proc else 0,
                      httpx_count_accuracy="exact" if exact else "lower_bound" if requests is not None else "unknown",
                      non_httpx_stack=sorted(signals.get("stacks",())),
                      unmetered_network=["browser_and_other_network_clients"],
                      observed_httpx_scope="all_httpx_in_media_run" if upstream_media else "platform_hosts_and_marked_audio")
        if t.platform=="bili":
            groups=signals.get("groups",{})
            report["observed_platform_httpx_by_group"]=groups if requests==sum(groups.values()) else None
            report["bili_send_gap_seconds"]=bili_send_gap
        if sample_cap:
            report.update(sample_post_cap=sample_cap,candidate_order="upstream_export")
        if candidate_limit and t.mode=="search":
            report.update(started_at=started_at,finished_at=now(),
                          not_covered=[*report["not_covered"],*([] if t.comments else ["comments"]),
                                       *([] if t.media else ["media_download"])])
        if failed=="platform_block_signal":
            store.failed(source,failed)
            return {**report,"status":"paused","reason":failed,"failure_kind":"platform_access_restricted",
                    "next_action":"check_platform_in_normal_client","manual_resume_required":True}
        if failed=="platform_rate_limit":
            report.update(status="rate_limited",failure_kind="platform_rate_limit",
                          next_action="wait_for_platform_budget",
                          platform_retry_after_seconds=signals.get("platform_retry_after",0))
        elif failed=="node_runtime_unavailable":
            report.update(failure_kind="local_setup",next_action="install_nodejs_and_restart_with_node_on_path")
        elif failed in {"crawler_setup_failed","crawler_start_failed","browser_launch_failed"}:
            report.update(failure_kind="local_setup",next_action="check_local_browser_and_dependencies")
        elif failed=="crawler_exit":
            report.update(failure_kind="collector_error",next_action="check_collector_before_retry")
        elif failed=="crawler_timeout":
            report.update(status="timeout",failure_kind="timeout",phase="comments" if t.comments else t.mode,
                          next_action="check_collector_before_retry",partial_export_probe=report["export_probe"])
        if report.get("failure_kind") == "local_setup":
            report["setup_error_hint"] = signals.get("setup_error_hint", "collector_process_start_failed")
        if manual_login:
            if failed=="login_cancelled":
                return {**report,"mode":"login","status":"cancelled","reason":failed}
            stage=signals.get("login_stage")
            if failed is None and signals.get("login_complete"):
                return {**report,"mode":"login","status":"ok","reason":None,"login_stage":"verified"}
            reason=failed
            if failed=="login_interaction_required":
                report.update(failure_kind="login_unverified",next_action="open_the_platform_window")
            elif failed=="login_session_unverified" or (stage=="checking_session" and failed in {None,"crawler_timeout"}):
                reason="login_session_unverified"
            elif failed in {None,"crawler_timeout","crawler_exit"} and stage=="qr_not_found":
                reason="login_qr_not_found"
            elif failed in {None,"crawler_timeout"} and stage=="qr_found":
                reason="login_timeout" if not observer or signals.get("qr_captured") else "login_qr_not_found"
            elif failed is None:
                reason="login_qr_not_found" if observer and stage=="login_page" else "login_unverified"
            if reason in {"login_unverified","login_qr_not_found","login_session_unverified","login_timeout"}:
                report.update(failure_kind="login_unverified",
                              next_action="check_login_page" if reason=="login_qr_not_found"
                              else "complete_and_verify_platform_login")
            return {**report,"mode":"login","status":"rate_limited" if failed=="platform_rate_limit" else "failed",
                    "reason":reason,"login_stage":stage}
        if failed=="login_required":
            return {**report,"status":"login_required","reason":failed,"failure_kind":"login_required",
                    "next_action":"complete_platform_login","manual_login_required":True}
        root=resolve_export_root(out,t.platform)
        try:
            if discovery_page and (discovery:=out/"bili-discovery.json").is_file():
                payload=json.loads(discovery.read_bytes())
                contents=payload["rows"]
                if payload["seen"] and not contents:
                    store.failed(source,"unrecognized_candidates")
                    return {**report,"status":"failed","reason":"unrecognized_candidates"}
                batch,invalid,_=_normalize_sample(t.platform,contents)
                report.update(export_row_counts=invalid,posts_indexable=len(batch.items))
                if contents and not batch.items:
                    store.failed(source,"unrecognized_candidates")
                    return {**report,"status":"failed","reason":"unrecognized_candidates"}
                for item in batch.items:
                    if "body" in item.coverage:
                        item.coverage["body"].reason="search-result description; not video speech or full detail"
                result=store.ingest(batch,candidate_limit=candidate_limit,metadata_only=True,query=t.selector)
                if failed:
                    store.failed(source,failed)
                return {**report,"status":"rate_limited" if failed=="platform_rate_limit"
                        else "timeout" if failed=="crawler_timeout"
                        else "partial" if failed else "ok","reason":failed,
                        "phase":"discovery","page":discovery_page,"has_more":payload["has_more"],
                        "posts_observed":len(contents),"upstream_rows_seen":payload["seen"],
                        "indexed_candidate_count":result["indexed_candidate_count"],"items":result["candidates"],
                        "candidates_truncated":result["indexed_candidate_count"]>len(result["candidates"]),
                        "candidate_order":"published_time" if t.latest else "platform_relevance",
                        "changed":result["changed"],"comments_observed":0}
            contents=jsonl(root,t.mode,"contents")
            if t.platform=="dy" and (playback_path:=out/"douyin-playback.jsonl").is_file():
                states={}
                for line in playback_path.read_bytes().splitlines():
                    try:
                        ident, state = json.loads(line)
                    except (ValueError, TypeError):
                        continue  # A killed collector may leave an incomplete final line.
                    if isinstance(ident, str) and state in ("prohibited","direct","mse_blob"):
                        states[ident]=state
                for row in contents:
                    if isinstance(row,dict) and (state:=states.get(str(row.get("aweme_id")))):
                        row["media_watch_playback"]=state
            selected_comments=jsonl(root,t.mode,"comments") if t.comments else None
            if not contents:
                store.failed(source,failed or "empty_or_unverified")
                if not failed:
                    return {**report,"status":"unverified_empty","reason":"empty_or_unverified",
                            "failure_kind":"unverified_empty","next_action":"check_source_before_retry"}
                return {**report,"status":"rate_limited" if failed=="platform_rate_limit"
                        else "request_budget_reached" if failed=="http_budget" else "timeout" if failed=="crawler_timeout" else "failed","reason":failed}
            batch,invalid,attached=_normalize_sample(t.platform,contents,selected_comments)
            report.update(export_row_counts=invalid,posts_indexable=len(batch.items))
            if not batch.items:
                store.failed(source,"export_not_imported")
                return {**report,"status":"failed","reason":failed or "export_not_imported"}
            if t.platform=="wb" and (sample_cap or t.mode=="creator"):
                for item in batch.items:
                    if "body" in item.coverage:
                        item.coverage["body"].reason="listing text; long-form expansion not requested"
            if t.media:
                alias_path=out/"bili_media_aliases.jsonl"
                aliases=dict(json.loads(line) for line in alias_path.read_bytes().splitlines()) if alias_path.exists() else {}
                batch,media=retain_media(store,batch,out/MC_EXPORT_PLATFORM.get(t.platform,t.platform)/"media",
                                         aliases=aliases,policy=policy,selected=policy_kinds)
                for reason,count in signals.get("media_skips",{}).items():
                    media["skip_reasons"][reason]=media["skip_reasons"].get(reason,0)+count
                    if reason in {"item_duration_limit","item_byte_limit"}:
                        media["skipped_by_budget"]+=count
                report["media"]=media
            result=store.ingest(batch,update_source_health=True,candidate_limit=candidate_limit,
                                metadata_only=(t.platform=="wb" and bool(sample_cap or t.mode=="creator")),
                                query=t.selector if t.mode=="search" else None)
            if t.mode=='search' and t.comments:
                report['comment_item_refs']=[hashlib.sha256(dump([batch.source,item.id]).encode()).hexdigest()
                                             for item in batch.items if item.sections.get('comments')]
            if detail_ref and selected_comments:
                report["comment_sample_ids"]=[e.id for item in batch.items
                    if hashlib.sha256(dump([batch.source,item.id]).encode()).hexdigest()==detail_ref
                    for e in item.sections.get("comments",[])][:80]
        except (ValueError,OSError,AttributeError,TypeError) as exc:
            store.failed(source,"export_not_imported")
            report["export_error_type"]=type(exc).__name__
            if failed=="platform_rate_limit":
                return {**report,"reason":failed,"import_error":"export_not_imported"}
            return {**report,"status":"failed","reason":"export_not_imported"}
        if failed:
            store.failed(source,failed)
            if failed=="crawler_timeout":
                report["partial_export_probe"]={**report["export_probe"],"posts":len(contents),
                                                "comments":len(selected_comments or [])}
        if candidate_limit:
            report.update(items=result["candidates"],indexed_candidate_count=result["indexed_candidate_count"],
                          candidates_truncated=result["indexed_candidate_count"]>len(result["candidates"]))
        return {**report,"posts_observed":len(contents),"comments_observed":len(selected_comments or []),
                "comment_sample_exported":bool(attached),"comments_indexed_in_sample":attached,
                "root_comments_observed":sum(not c.parent_id for item in batch.items for c in item.sections.get("comments",[])),
                "changed":result["changed"],"reason":failed}


EXTENSIONS={".jpg":"image",".jpeg":"image",".png":"image",".webp":"image",".gif":"image",
            ".mp4":"video",".webm":"video",".m4a":"audio",".mp3":"audio"}


def video_duration(path):
    ffprobe=shutil.which("ffprobe")
    if not ffprobe:
        return None
    container={".mp4":"mov",".webm":"matroska",".m4a":"mov",".mp3":"mp3"}[path.suffix.lower()]
    try:
        result=subprocess.run([ffprobe,"-v","error","-protocol_whitelist","file,pipe","-f",container,
                               "-show_entries","format=duration","-of","default=nw=1:nk=1",str(path)],
                              stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=3,check=True)
        duration=round(float(result.stdout)*1000)
        return duration if duration>0 else None
    except (ValueError,OverflowError,OSError,subprocess.SubprocessError):
        return None


def retain_media(store, batch, root, *, aliases=None,policy=None,selected=None):
    """Copy known emitted formats into a fixed local vault; the index holds exact references."""
    vault=store.path.parent/"media-watch-assets"
    if vault.is_symlink():
        raise ValueError("media vault may not be a symlink")
    vault.mkdir(mode=0o700,exist_ok=True)
    with (vault/".vault.lock").open("a") as lock:
        compat.flock(lock,compat.LOCK_EX)
        return _retain_media(batch,root,vault,aliases=aliases,policy=policy,selected=selected)


def _retain_media(batch,root,vault,*,aliases,policy=None,selected=None):
    cap=policy.vault_cap_bytes if policy else MEDIA_CAP
    available=cap-sum(p.stat().st_size for p in vault.iterdir() if p.is_file() and not p.is_symlink())
    data=batch.model_dump(mode="json",exclude_unset=True)
    count=skipped=0
    rejected={}
    def skip(reason):
        rejected[reason]=rejected.get(reason,0)+1
    kinds={}
    for item in data["items"]:
        ident=item["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+",ident):
            continue
        native=(aliases or {}).get(ident,ident)
        if not re.fullmatch(r"[A-Za-z0-9_-]+",native):
            continue
        directory=root/native
        if not directory.is_dir() or directory.is_symlink():
            continue
        rows=item.setdefault("sections",{}).get("attachments",[])
        prohibited=any(isinstance(row.get("value"),dict) and row["value"].get("playback")=="prohibited"
                       for row in rows)
        item_used=item_time=0
        for p in sorted(directory.iterdir()):
            kind=EXTENSIONS.get(p.suffix.lower())
            if not kind or p.is_symlink() or not p.is_file():
                continue
            if kind in {"audio","video"} and prohibited:
                skip("author_download_disabled")
                continue
            if selected is not None and kind not in selected:
                skip("excluded_kind")
                continue
            size=p.stat().st_size
            if not size or item_used+size>(policy.per_item_max_bytes if policy else MEDIA_CAP):
                skipped+=1
                skip("item_byte_limit")
                continue
            duration=video_duration(p) if kind in {"video","audio"} else None
            if policy and kind in {"video","audio"} and (duration is None or item_time+duration>policy.per_item_max_seconds*1000):
                skip("duration_unverified" if duration is None else "item_duration_limit")
                skipped+=int(duration is not None)
                continue
            with p.open("rb") as stream:
                fingerprint=hashlib.sha256()
                for block in iter(lambda:stream.read(1024*1024),b""):
                    fingerprint.update(block)
            media_id=fingerprint.hexdigest()
            file=vault/(media_id+p.suffix.lower())
            if file.is_symlink():
                skip("invalid_vault_entry")
                continue
            if not file.exists():
                if size>available:
                    skipped+=1
                    skip("vault_capacity")
                    continue
                with NamedTemporaryFile(dir=vault,prefix=".copy-",delete=False) as dst:
                    staging=Path(dst.name)
                try:
                    with p.open("rb") as src,staging.open("wb") as dst:
                        shutil.copyfileobj(src,dst)
                    staging.replace(file)
                finally:
                    staging.unlink(missing_ok=True)
                available-=size
            evidence_id=f"file-{media_id}"
            if any(entry["id"]==evidence_id for entry in rows):
                continue
            item_used+=size
            item_time+=duration or 0
            rows.append({"id":evidence_id,"text":p.name,"origin":"source",
                         "value":{"kind":kind,"local_path":str(file),"bytes":size,"sha256":media_id,
                                  **({"duration_ms":duration} if duration is not None else {}),
                                  **({"media_role":"program_audio"} if batch.source=="mediacrawler-bili"
                                     and p.name=="audio.m4a" and selected is not None and "video" not in selected else {}),
                                  "content_analyzed":False}})
            count+=1
            kinds[kind]=kinds.get(kind,0)+1
        if rows:
            item["sections"]["attachments"]=rows
            item.setdefault("coverage",{})["attachments"]={"state":"sampled","reason":"observed references and downloaded files; no media understanding"}
    return Batch.model_validate(data),{"files_indexed":count,"file_kinds":kinds,
                                       "skipped_by_budget":skipped,"skip_reasons":rejected,"vault_max_bytes":cap}
