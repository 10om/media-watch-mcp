"""A separate local-only browser UI for operator login; never mounted on MCP."""
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic, time
from urllib.parse import parse_qs, urlsplit
import sys

from . import capabilities, collect, platform_compat as compat
from .guard import locked_state, run_locks
from .onboarding import classify
from .store import now

ACTIVE = {"launching","waiting_scan","qr_ready","checking_session"}
LOGIN_SECONDS = 120
ASSETS = {
    "/": ("index.html", "text/html"),
    "/accounts.js": ("accounts.js", "text/javascript"),
    "/accounts.css": ("accounts.css", "text/css"),
}


@dataclass
class Session:
    id: str = field(default_factory=lambda:secrets.token_urlsafe(24))
    state: str = "launching"
    deadline: float = 0
    mode: str = "web"
    qr: str | None = None
    reason: str | None = None
    next_action: str | None = None
    setup_error_hint: str | None = None
    qr_not_found: bool = False
    cancel: Event = field(default_factory=Event)
    thread: Thread | None = None

    def public(self, qr=False):
        return {"session_id":self.id,"state":self.state,"mode":self.mode,"reason":self.reason,"next_action":self.next_action,
                "setup_error_hint":self.setup_error_hint,
                "qr_not_found":self.qr_not_found,
                "seconds_remaining":max(0,int(self.deadline-monotonic()+0.999)) if self.state in ACTIVE else None,
                **({"qr_png":self.qr} if qr and self.state=="qr_ready" and self.qr and self.deadline>monotonic() else {})}


class Accounts:
    def __init__(self,store,cfg):
        self.store,self.cfg=store,cfg
        self.enabled=(set(cfg.live_search_platforms)|set(cfg.detail_platforms)|
                      {t.platform for t in cfg.targets.values()}) if cfg else set()
        self.lock=Lock()
        self.sessions={}
        self.closed=False

    def start(self,platform,web=True):
        with self.lock:
            old=self.sessions.get(platform)
            if self.closed:
                return {"status":"failed","reason":"shutting_down","next_action":"wait_for_shutdown"}
            if old and old.state in ACTIVE:
                return {"status":"ok",**old.public()}
            s=self.sessions[platform]=Session(deadline=monotonic()+(LOGIN_SECONDS if web else 240),
                                              mode="web" if web else "desktop")
            s.thread=Thread(target=self._work,args=(platform,s,web),daemon=False)
            s.thread.start()
            return {"status":"ok",**s.public()}

    def _work(self,platform,s,web):
        def update(stage,qr):
            with self.lock:
                if s.cancel.is_set():
                    return
                if stage=="qr_ready":
                    s.state,s.qr=stage,qr
                    s.qr_not_found=False
                elif stage=="checking_session":
                    s.state,s.qr=stage,None
                elif stage in {"login_page","qr_not_found"} and s.state!="qr_ready":
                    s.state="waiting_scan"
                    s.qr_not_found=stage=="qr_not_found"
        try:
            result=classify(collect.login(self.store,self.cfg,platform,observer=update if web else None,cancel=s.cancel))
        except Exception:
            result={"status":"failed","reason":"local_login_failed","next_action":"run_media_watch_doctor"}
        with self.lock:
            reason=result.get("reason")
            hints={
                "crawler_start_failed":("browser_launch_failed","run_media_watch_doctor"),
                "login_qr_not_found":("qrcode_not_found","open_the_platform_window"),
                "login_session_unverified":("post_login_check_failed","verify_the_platform_session_in_its_window"),
                "platform_block_signal":("platform_access_restricted","review_platform_status_in_normal_client"),
                "login_timeout":("timeout","open_the_platform_window" if web and not s.qr else "wait_until_eligible"),
            }
            s.reason,s.next_action=hints.get(reason,(reason,result.get("next_action")))
            s.setup_error_hint=result.get("setup_error_hint")
            s.state=("success" if result["status"]=="ok" else "cancelled" if reason=="login_cancelled" else
                     "timeout" if reason in {"crawler_timeout","login_timeout"} else "failed")
            s.qr=None

    def status(self,platform,session_id):
        with self.lock:
            s=self.sessions.get(platform)
            if not s or not secrets.compare_digest(s.id,session_id):
                return {"status":"not_found","reason":"unknown_session"}
            return s.public(qr=True)

    def cancel(self,platform):
        with self.lock:
            s=self.sessions.get(platform)
            if s and s.state in ACTIVE:
                s.cancel.set()
                s.qr=None
            return {"status":"ok"}

    def logout(self,platform,confirmation):
        if confirmation!=platform:
            return {"status":"failed","reason":"confirm_platform_logout","next_action":"confirm_in_local_ui"}
        with self.lock:
            s=self.sessions.get(platform)
            if s and s.state in ACTIVE:
                return {"status":"busy","reason":"login_in_progress","next_action":"cancel_login_and_wait_for_cleanup"}
            try:
                with run_locks(self.cfg.checkout,platform):
                    data=Path(self.cfg.checkout)/"browser_data"
                    root=data/f"{platform}_user_data_dir"
                    if data.exists() and not compat.plain_directory(data):
                        raise OSError("unsafe profile parent")
                    if root.exists() or root.is_symlink():
                        if not compat.plain_directory(root):
                            raise OSError("unsafe profile")
                        shutil.rmtree(root)
                    # Preserve cooldowns, refusals and attempt history when logging out.
                    with locked_state(self.cfg.checkout) as (state,save):
                        state.latest[platform]={"status":"login_required","reason":"profile_removed","checked_at":now()}
                        state.followups.pop(platform,None)
                        save()
            except BlockingIOError:
                return {"status":"busy","reason":"profile_in_use","next_action":"wait_for_the_active_collection"}
            except (OSError,ValueError):
                return {"status":"failed","reason":"profile_removal_failed","next_action":"check_profile_path_and_permissions"}
            self.sessions.pop(platform,None)
            return {"status":"ok"}

    def summary(self):
        latest={}
        eligibility={}
        try:
            if self.cfg and self.cfg.checkout:
                with locked_state(self.cfg.checkout) as (state,_):
                    latest=state.latest
                    current=time()
                    for platform in self.enabled:
                        stopped=state.check(platform,current,self.cfg.limits,manual_login=True)
                        if stopped:
                            eligibility[platform]={key:stopped[key] for key in ("status","reason","retry_after_seconds")
                                                   if key in stopped}
        except (OSError,ValueError):
            pass
        with self.lock:
            result={}
            for platform in collect.DIRECT_DOMAINS:
                s=self.sessions.get(platform)
                row=latest.get(platform,{})
                profile=collect.login_status(self.cfg,platform) if platform in self.enabled else "not_configured"
                state=("not_configured" if profile=="not_configured" else "login_in_progress" if s and s.state in ACTIVE
                       else "not_logged_in" if profile in {"profile_missing","profile_incompatible","profile_unsafe"}
                       else "last_check_verified" if row.get("login_stage")=="verified" or s and s.state=="success" and not row.get("reason")
                       else "unverified")
                result[platform]={"state":state,"last_checked_at":row.get("checked_at"),
                                  "profile_status":profile,
                                  "last_failure":row.get("reason"),"profile_present":profile not in {"profile_missing","not_configured"},
                                  "login_hold":eligibility.get(platform),
                                  "session":s.public() if s else None}
            return {"accounts":result,"environment":{"platform":sys.platform,
                     "desktop_window_available":compat.desktop_available(),"web_qr_available":bool(self.enabled)}}

    def close(self):
        with self.lock:
            self.closed=True
            sessions=list(self.sessions.values())
            for s in sessions:
                s.cancel.set()
        for s in sessions:
            if s.thread:
                s.thread.join()


class LocalHTTP(ThreadingHTTPServer):
    daemon_threads=True

    def __init__(self,port,accounts):
        self.accounts=accounts
        super().__init__(("127.0.0.1",port),Handler)
        self.host=f"127.0.0.1:{self.server_port}"
        if self.server_port==80:
            self.host="127.0.0.1"


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*_):
        pass

    def setup(self):
        super().setup()
        self.request.settimeout(5)

    def send_value(self,code,value,kind="application/json"):
        if kind=="application/json":
            value=json.dumps(value,ensure_ascii=False)
        data=value.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type",kind+"; charset=utf-8")
        self.send_header("Content-Length",str(len(data)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy","default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                         "img-src data:; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass

    def allowed(self,mutation=False):
        origins=self.headers.get_all("Origin") or []
        return (self.headers.get_all("Host")==[self.server.host]
                and (origins==["http://"+self.server.host] or not origins and not mutation)
                and self.headers.get("Sec-Fetch-Site","same-origin") in {"same-origin","none"})

    def do_GET(self):
        if not self.allowed():
            return self.send_value(403,{"reason":"local_origin_required"})
        path=urlsplit(self.path)
        if path.path in ASSETS:
            filename,kind=ASSETS[path.path]
            value=files("media_watch").joinpath("account_ui",filename).read_text(encoding="utf-8")
            return self.send_value(200,value,kind)
        if path.path=="/accounts":
            return self.send_value(200,self.server.accounts.summary())
        if path.path=="/capabilities":
            accounts=self.server.accounts
            try:
                result=capabilities.catalog(accounts.store,accounts.cfg)
            except (OSError, sqlite3.Error):
                return self.send_value(503,{"reason":"local_state_unavailable"})
            return self.send_value(200,result)
        segments=path.path.split("/")
        if len(segments)==5 and segments[1]=="accounts" and segments[3:]==["login","status"]:
            sid=parse_qs(path.query).get("session_id",[""])[0]
            if not sid.isascii() or len(sid)>64:
                return self.send_value(400,{"reason":"invalid_session"})
            return self.send_value(200,self.server.accounts.status(segments[2],sid))
        self.send_value(404,{"reason":"not_found"})

    def do_POST(self):
        if not self.allowed(True):
            return self.send_value(403,{"reason":"local_origin_required"})
        if self.headers.get_content_type()!="application/json" or self.headers.get("Transfer-Encoding"):
            return self.send_value(415,{"reason":"json_required"})
        try:
            length=int(self.headers.get("Content-Length","0"))
            if not 1<=length<=512:
                raise ValueError()
            body=json.loads(self.rfile.read(length))
            if not isinstance(body,dict):
                raise ValueError()
        except (OSError,ValueError):
            return self.send_value(400,{"reason":"invalid_request"})
        parts=urlsplit(self.path).path.split("/")
        a=self.server.accounts
        if len(parts)!=4 or parts[1]!="accounts" or parts[2] not in a.enabled:
            return self.send_value(404,{"reason":"platform_not_enabled"})
        platform,action=parts[2:]
        result=(a.start(platform,action=="login") if action in {"login","desktop"} else
                a.cancel(platform) if action=="cancel" else a.logout(platform,body.get("confirm")) if action=="logout"
                else None)
        self.send_value(200,result) if result is not None else self.send_value(404,{"reason":"not_found"})


def serve(store,cfg,port):
    accounts=Accounts(store,cfg)
    with LocalHTTP(port,accounts) as server:
        print(f"Media Watch Accounts: http://{server.host}/",flush=True)
        try:
            server.serve_forever()
        finally:
            accounts.close()
