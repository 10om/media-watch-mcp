"""A separate local-only browser UI for operator login; never mounted on MCP."""
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import shutil
from threading import Event, Lock, Thread
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from . import collect, platform_compat as compat
from .guard import locked_state, run_locks
from .onboarding import classify
from .store import now

ACTIVE = {"launching","waiting_scan","qr_ready","checking_session"}
LOGIN_SECONDS = 120
HTML = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="referrer" content="no-referrer">
<title>Media Watch Accounts</title><h1>Media Watch Accounts / 平台登录</h1>
<p>Local desktop only. Complete verification in the normal platform window if required.</p>
<p>仅本机桌面使用。平台要求验证时，请在平台窗口手动操作。</p>
<div id="accounts"></div><script src="/accounts.js" defer></script></html>"""
SCRIPT = """
const box = document.querySelector('#accounts'), views=new Map(), requested=new Set();
async function api(path, data) {
    const res=await fetch(path,data===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    return await res.json();
}
function btn(name,f) {
    const button=document.createElement('button'); button.textContent=name;
    button.onclick=async()=>{button.disabled=true; try{await f()}finally{button.disabled=false}};
    return button;
}
function row(p) {
    if(views.has(p)) return views.get(p);
    const section=document.createElement('section'), title=document.createElement('h2'),
        status=document.createElement('p'), qr=document.createElement('img');
    title.textContent=p; qr.hidden=true; qr.alt='Login QR / 登录二维码';
    const action=(name,data)=>btn(name,async()=>{
        const r=await api('/accounts/'+p+'/'+data.action,data.body||{});
        if(r.session_id && (data.action==='login'||data.action==='desktop')) requested.add(r.session_id);
        await refresh();
        if(r.reason) status.textContent=r.reason+(r.next_action?' · '+r.next_action:'');
    });
    section.append(title,
      action('Scan QR / 扫码',{action:'login'}),
      action('Open window / 打开窗口',{action:'desktop'}),
      action('Cancel / 取消',{action:'cancel'}),
      btn('Log out / 退出登录',async()=>{
        if(!confirm('Delete this platform’s local browser profile? / 确认清除此平台的登录目录？')) return;
        const r=await api('/accounts/'+p+'/logout',{confirm:p});
        await refresh();
        if(r.reason) status.textContent=r.reason+(r.next_action?' · '+r.next_action:'');
      }),status,qr);
    box.append(section); const v={status,qr}; views.set(p,v); return v;
}
let pending=false;
async function refresh() {
  if(pending) return;
  pending=true;
  try {
    const all=await api('/accounts');
    for(const [p,a] of Object.entries(all.accounts)) {
      const v=row(p), s=a.session;
      let message=[a.state,a.last_checked_at,a.last_failure].filter(Boolean);
      if(s) {
        message.push(s.state);
        if(s.seconds_remaining!==null) message.push(s.seconds_remaining+' s');
        if(s.reason) message.push(s.reason);
        if(s.next_action) message.push(s.next_action);
      }
      v.status.textContent=message.join(' · ');
      let url=null;
      if(s && s.state==='qr_ready' && requested.has(s.session_id)) {
        const result=await api('/accounts/'+p+'/login/status?session_id='+encodeURIComponent(s.session_id));
        if(result.qr_png) url='data:image/png;base64,'+result.qr_png;
      }
      v.qr.hidden=!url;
      if(url && v.qr.getAttribute('src')!==url) v.qr.setAttribute('src',url);
      if(!url) v.qr.removeAttribute('src');
      if(s && s.seconds_remaining===null) requested.delete(s.session_id);
    }
  } finally {pending=false}
}
refresh(); setInterval(refresh,2000);
"""


@dataclass
class Session:
    id: str = field(default_factory=lambda:secrets.token_urlsafe(24))
    state: str = "launching"
    deadline: float = 0
    qr: str | None = None
    reason: str | None = None
    next_action: str | None = None
    cancel: Event = field(default_factory=Event)
    thread: Thread | None = None

    def public(self, qr=False):
        return {"session_id":self.id,"state":self.state,"reason":self.reason,"next_action":self.next_action,
                "seconds_remaining":max(0,int(self.deadline-monotonic()+0.999)) if self.state in ACTIVE else None,
                **({"qr_png":self.qr} if qr and self.state=="qr_ready" and self.qr and self.deadline>monotonic() else {})}


class Accounts:
    def __init__(self,store,cfg):
        self.store,self.cfg=store,cfg
        self.enabled=set(cfg.live_search_platforms)|set(cfg.detail_platforms)|{t.platform for t in cfg.targets.values()}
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
            s=self.sessions[platform]=Session(deadline=monotonic()+(LOGIN_SECONDS if web else 240))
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
                elif stage=="checking_session":
                    s.state,s.qr=stage,None
                elif stage in {"login_page","qr_not_found"} and s.state!="qr_ready":
                    s.state="waiting_scan"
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
        try:
            if self.cfg.checkout:
                with locked_state(self.cfg.checkout) as (state,_):
                    latest=state.latest
        except (OSError,ValueError):
            pass
        with self.lock:
            result={}
            for platform in collect.DIRECT_DOMAINS:
                s=self.sessions.get(platform)
                row=latest.get(platform,{})
                profile=collect.login_status(self.cfg,platform) if platform in self.enabled else "not_configured"
                state=("not_configured" if profile=="not_configured" else "login_in_progress" if s and s.state in ACTIVE
                       else "not_logged_in" if profile=="profile_missing"
                       else "last_check_verified" if row.get("login_stage")=="verified" or s and s.state=="success"
                       else "unverified")
                result[platform]={"state":state,"last_checked_at":row.get("checked_at"),
                                  "last_failure":row.get("reason"),"session":s.public() if s else None}
            return {"accounts":result}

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
        self.send_header("Content-Security-Policy","default-src 'none'; script-src 'self'; connect-src 'self'; "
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
        if path.path=="/":
            return self.send_value(200,HTML,"text/html")
        if path.path=="/accounts.js":
            return self.send_value(200,SCRIPT,"text/javascript")
        if path.path=="/accounts":
            return self.send_value(200,self.server.accounts.summary())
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
