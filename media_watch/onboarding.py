"""Local setup and diagnostics. Live checks are individually opt-in."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
from urllib.request import urlopen
import zipfile

from pydantic import ValidationError

from . import capabilities, platform_compat as compat
from .capabilities import KEYS
from .collect import Config, isolate_incompatible_profile, login_status
from .guard import RunBusy, run_locks
from .mediacrawler import PROFILES
from .store import Store

REV = "6b1f1693af27026be53044c6f091859c158e7c7b"
ARCHIVE_SHA256 = "af159183e8f5e9d39adf36bf05508f34c99ff7fb5e551f68a61ec103f91f95db"
ARCHIVE = "https://codeload.github.com/NanmiCoder/MediaCrawler/zip/" + REV
MAX_ARCHIVE = 32 * 1024 * 1024
MC_FILES = ("main.py", "config/base_config.py", "requirements.txt", "LICENSE")
MC_HASHES = {
    "main.py": "32339cb53f87c15e954d4d179bd58d2ce27dba457e7315955f4cc12de0cff75a",
    "config/base_config.py": "d9ab02b1b40a4d02382e501ce332f6aa561061ad5059424fe96219ed75d7783a",
    "requirements.txt": "e5a9778096a55fec6a120b16b40fcf56a7280fc31511ae4db559b63b65059cad",
    "LICENSE": "aeff21de8609bec9d6e939bbbba7c2914ae0a6e7c9470ea7945c03f7d17a2a33",
    "media_platform/xhs/login.py": "df55a0b3d50c91914b0b8e7294a5c2e2b45b2e97afa680d3f2c8015f603ba79d",
    "media_platform/xhs/core.py": "ada5917ea2b5f5bbd66940f1e9279e6168b82337357344fb6dcb6a2cd536981b",
    "tools/crawler_util.py": "b6d2583a2b580471598e26fa9382d8307353f7af552e745b1cc5348a796119fb",
}
BROWSER_PROBE = """import sys
from pathlib import Path
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    if not Path(p.chromium.executable_path).is_file():
        sys.exit(3)
    if sys.argv[1] == 'launch':
        browser = p.chromium.launch(headless=True)
        try:
            if browser.new_page().url != 'about:blank':
                sys.exit(4)
        finally:
            browser.close()
"""


class SetupError(ValueError):
    def __init__(self, reason, next_action):
        super().__init__(reason)
        self.reason, self.next_action = reason, next_action

    def result(self):
        return {"status":"failed", "reason":self.reason, "next_action":self.next_action}


@dataclass(frozen=True)
class Layout:
    root: Path

    @classmethod
    def local(cls, value=None):
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") if compat.WINDOWS else (
            Path.home() / "Library/Application Support" if sys.platform=="darwin" else
            Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"))
        return cls(Path(value or os.environ.get("MEDIA_WATCH_HOME") or base / "media-watch").expanduser().resolve())

    @property
    def db(self):
        return self.root / "index.sqlite3"

    @property
    def config(self):
        return self.root / "collector.json"

    @property
    def runtime(self):
        return self.root / "collector-runtime"

    @property
    def checkout(self):
        return self.root / ("MediaCrawler-" + REV[:12])

    @property
    def browsers(self):
        return self.root / "browsers"

    @property
    def python(self):
        return self.runtime / ("Scripts/python.exe" if compat.WINDOWS else "bin/python")


def _read_config(path):
    try:
        return Config.load(path)
    except FileNotFoundError:
        raise SetupError("collector_config_missing", "run_media_watch_init") from None
    except (OSError, ValueError, ValidationError):
        raise SetupError("collector_config_invalid", "check_collector_config_schema_and_paths") from None


def _download(dest):
    digest = hashlib.sha256()
    with urlopen(ARCHIVE, timeout=30) as response, dest.open("wb") as file:
        size = 0
        while chunk := response.read(65536):
            size += len(chunk)
            if size > MAX_ARCHIVE:
                raise SetupError("archive_size_limit", "check_adapter_release")
            digest.update(chunk)
            file.write(chunk)
    if digest.hexdigest() != ARCHIVE_SHA256:
        raise SetupError("archive_checksum_mismatch", "check_adapter_release")


def _checkout_changes(root):
    changed=[]
    for name,expected in MC_HASHES.items():
        path=root/name
        try:
            with path.open("rb") as file:
                data=file.read(512*1024+1)
            if hashlib.sha256(data).hexdigest()!=expected:
                changed.append(name)
        except OSError:
            changed.append(name)
    return changed


def _fetch(layout):
    if layout.checkout.exists():
        if _checkout_changes(layout.checkout):
            raise SetupError("adapter_checkout_incomplete", "use_a_new_data_directory_or_repair_the_checkout")
        return
    try:
        with tempfile.TemporaryDirectory(dir=layout.root) as tmp:
            root = Path(tmp)
            archive = root / "upstream.zip"
            _download(archive)
            with zipfile.ZipFile(archive) as zipped:
                # The checksum covers the complete archive. zipfile also strips
                # drive, absolute and parent components on extraction.
                zipped.extractall(root)
            source = root / ("MediaCrawler-" + REV)
            if not all((source / f).is_file() for f in MC_FILES):
                raise SetupError("adapter_archive_incomplete", "check_adapter_release")
            source.rename(layout.checkout)
    except (OSError, zipfile.BadZipFile):
        raise SetupError("adapter_download_or_extract_failed", "check_network_and_data_directory") from None


def _installer(layout, args, stage):
    env = {**os.environ,"PLAYWRIGHT_BROWSERS_PATH":str(layout.browsers)}
    for key in ("PYTHONPATH","PYTHONHOME","VIRTUAL_ENV",*(k for names in KEYS.values() for k in names)):
        env.pop(key, None)
    print("Media Watch setup:", stage, file=sys.stderr, flush=True)
    try:
        subprocess.run(args, stdout=sys.stderr, stderr=sys.stderr, timeout=1200, env=env, check=True)
    except (OSError, subprocess.SubprocessError):
        raise SetupError(stage, "check_setup_output_and_rerun_init") from None


def _browser_check(cfg, *, launch=False):
    if not Path(cfg.python).is_file():
        return {"status":"missing", "next_action":"run_media_watch_init"}
    try:
        env = compat.collector_environment()
        if cfg.browser_path:
            env["PLAYWRIGHT_BROWSERS_PATH"] = cfg.browser_path
        result = subprocess.run([cfg.python,"-I","-c",BROWSER_PROBE,"launch" if launch else "locate"],
                                capture_output=True, env=env, timeout=20)
        if result.returncode == 0:
            return {"status":"launch_verified" if launch else "installed_unverified", "channel":"playwright_chromium"}
        if result.returncode == 3:
            return {"status":"missing", "next_action":"install_playwright_chromium"}
    except (OSError, subprocess.SubprocessError):
        pass
    return {"status":"failed", "next_action":("check_playwright_os_dependencies_and_collector_python"
                                               if launch else "check_collector_python_and_playwright")}


def _windows_collector_runtime(cfg):
    """Check the isolated child environment without importing any platform adapter."""
    if not Path(cfg.python).is_file():
        return {"status":"missing", "next_action":"run_media_watch_init"}
    env=compat.collector_environment()
    required=("USERNAME","PATHEXT")
    missing=[key for key in required if not env.get(key)]
    if missing:
        return {"status":"failed","reason":"windows_collector_environment_missing","variables":missing,
                "next_action":"start_media_watch_from_a_windows_user_session"}
    probe = (
        "import getpass, sys\n"
        "try:\n    getpass.getuser()\n"
        "except (ImportError, OSError):\n    sys.exit(3)\n"
        "try:\n    import execjs\n"
        "except ImportError:\n    sys.exit(4)\n"
        "try:\n    print(execjs.get('Node').eval('process.version'))\n"
        "except Exception:\n    sys.exit(5)\n"
    )
    try:
        result = subprocess.run([cfg.python, "-I", "-c", probe],
                                env=env, capture_output=True, timeout=12)
    except (OSError, subprocess.SubprocessError):
        return {"status":"failed", "next_action":"check_collector_python"}
    if result.returncode == 0:
        version=result.stdout.strip()
        return {"status":"verified", "runtime":"node", "node_on_collector_path":True,
                "version":version.decode("ascii") if re.fullmatch(rb"v\d+\.\d+\.\d+",version) else None}
    reason, action = {
        3: ("windows_username_unavailable", "run_under_a_windows_user_account"),
        4: ("execjs_unavailable", "install_collector_dependencies"),
        5: ("node_runtime_unavailable", "install_nodejs_and_restart_with_node_on_path"),
    }.get(result.returncode, ("collector_runtime_failed", "check_collector_python"))
    return {"status":"failed", "reason":reason, "next_action":action,
            "node_on_collector_path":bool(shutil.which("node",path=env.get("PATH","")))}


def init(layout, *, index_only=False, db=None):
    layout.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(compat.open_append_private(layout.root / ".setup.lock"), "ab") as lock:
        try:
            compat.flock(lock, compat.LOCK_EX | compat.LOCK_NB)
        except BlockingIOError:
            raise SetupError("setup_in_progress", "wait_for_the_current_init") from None
        Store(db or layout.db)
        if index_only:
            return {"status":"ok","mode":"index_only","db":str(db or layout.db)}
        existing = _read_config(layout.config) if layout.config.exists() else None
        if existing is not None and (existing.checkout != str(layout.checkout) or existing.python != str(layout.python)):
            return {"status":"ok","mode":"existing_config_preserved","db":str(db or layout.db),
                    "config":str(layout.config),"next_action":"run_media_watch_doctor"}
        if sys.version_info < (3,11):
            raise SetupError("collector_python_3_11_required", "install_media_watch_with_python_3_11_or_later")
        _fetch(layout)
        if not layout.python.is_file():
            _installer(layout, [sys.executable,"-m","venv",str(layout.runtime)], "collector_venv_failed")
        cfg = existing or Config(checkout=str(layout.checkout),python=str(layout.python),
                                 browser_path=str(layout.browsers),
                                 live_search_platforms=list(PROFILES),detail_platforms=list(PROFILES))
        if _browser_check(cfg)["status"] != "installed_unverified":
            _installer(layout,[str(layout.python),"-I","-m","pip","install","-r",
                              str(layout.checkout / "requirements.txt")],"collector_dependencies_failed")
            browser_env = cfg.browser_path or str(layout.browsers)
            if browser_env != str(layout.browsers):
                raise SetupError("custom_browser_path_missing", "install_chromium_at_the_configured_path")
            _installer(layout,[str(layout.python),"-I","-m","playwright","install","chromium"],"browser_install_failed")
            if _browser_check(cfg)["status"] != "installed_unverified":
                raise SetupError("browser_install_unverified", "check_collector_python_and_playwright")
        if not existing:
            # Never overwrite a platform configuration supplied by the operator.
            with layout.config.open("x", encoding="utf-8") as file:
                file.write(cfg.model_dump_json(indent=2, exclude_defaults=True) + "\n")
        return {"status":"ok","mode":"managed_collector","db":str(db or layout.db),
                "config":str(layout.config),"adapter_revision":REV,"next_action":"run_media_watch_doctor"}


def _port(port):
    try:
        with socket.socket() as sock:
            if compat.WINDOWS:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("127.0.0.1", port))
    except OSError:
        return {"status":"occupied_or_unavailable","next_action":"check_the_listener_or_choose_another_port"}
    return {"status":"available"}


def startup_check():
    zones = compat.missing_timezones()
    if zones:
        raise SetupError("timezone_data_missing:" + ",".join(zones), "install_tzdata_in_the_media_watch_environment")


def load_config(layout, override=None, *, required=True):
    path = Path(override).expanduser().resolve() if override else layout.config
    return _read_config(path) if required or path.exists() else None


def mcp_config(layout, db, config=None, *, client="mcp"):
    """Generate a working-directory independent stdio entry; secrets stay local."""
    if not Path(db).is_file():
        raise SetupError("index_missing","run_media_watch_init")
    load_config(layout,config,required=bool(config))
    args=["-E","-m","media_watch","--home",str(layout.root),"--db",str(db),"serve"]
    if config:
        args.extend(["--collector-config",str(Path(config).expanduser().resolve())])
    entry={"command":sys.executable,"args":args}
    if client=="hermes":
        return {"mcp_servers":{"media_watch":{**entry,"timeout":160}}}
    return {"mcpServers":{"media-watch":entry}}


def demo(store):
    from .models import Batch

    batch=Batch.model_validate({"source":"media-watch-demo","items":[{
        "id":"coffee-price-update","title":"Coffee menu update / 咖啡菜单更新（虚构演示）",
        "url":"https://example.org/media-watch-demo/coffee-menu",
        "sections":{"body":[{"id":"notice","origin":"source",
            "text":"Fictional demo only: the café lists a new seasonal coffee for 24 CNY. "
                   "虚构示例：这家咖啡店新增一款季节咖啡，菜单标价 24 元。"}]},
        "coverage":{"body":{"state":"sampled","reason":"fictional demonstration excerpt"}},
    }]})
    return {**store.ingest(batch),"demo":True,"next_query":"coffee"}


def doctor(layout, *, db=None, config=None, port=8000, index_only=False, validate=None):
    zones = compat.missing_timezones()
    checks = {"python":{"status":"ok","version":sys.version.split()[0],"collector_setup_python_ready":sys.version_info>=(3,11)},
              "os":{"status":"ok","platform":sys.platform,"lock":"LockFileEx" if compat.WINDOWS else "flock",
                    "child_cleanup":"job_object" if compat.WINDOWS else "process_group"},
              "timezone":{"status":"missing" if zones else "ok", "zones_missing":zones,
                          **({"next_action":"install_tzdata_in_the_media_watch_environment"} if zones else {})},
              "desktop":{"status":"available_unverified" if compat.desktop_available() else "unavailable",
                         "required_for":"desktop_window_login","headless_does_not_prove_login":True},
              "port":{"port":port,**_port(port)}}
    checks["keys"] = {name:{"status":"configured_unverified" if all(os.environ.get(k,"").strip() for k in env)
                            else "not_configured","environment":list(env)} for name,env in KEYS.items()}
    problems = bool(zones)
    cfg = None
    try:
        cfg = load_config(layout,config,required=not index_only)
        checks["collector_config"] = {"status":"ok" if cfg else "skipped"}
    except SetupError as exc:
        checks["collector_config"] = exc.result()
        problems = True
    if cfg and cfg.checkout and not index_only:
        root = Path(cfg.checkout)
        missing = [f for f in MC_FILES if not (root / f).is_file()]
        managed=root==layout.checkout
        changed=_checkout_changes(root) if managed else []
        checks["checkout"] = {"status":"incomplete" if missing else "snapshot_changed" if changed else
                              "snapshot_key_files_verified" if managed else "external_present_unverified",
                              "missing":missing,"managed_path":managed,"changed":changed,
                              "next_action":"repair_or_reinstall_the_collector_checkout" if missing or changed else None}
        checks["browser"] = _browser_check(cfg,launch=True)
        if compat.WINDOWS:
            checks["collector_runtime"] = _windows_collector_runtime(cfg)
            problems |= checks["collector_runtime"]["status"] != "verified"
            env=compat.collector_environment()
            missing_env=[key for key in ("USERNAME","PATHEXT") if not env.get(key)]
            checks["os"]["collector_environment_missing"]=missing_env
            checks["os"]["collector_environment_restored"]=[
                key for key in ("USERNAME","PATHEXT") if env.get(key) and not os.environ.get(key)]
            problems |= bool(missing_env)
        platforms = set(cfg.live_search_platforms) | set(cfg.detail_platforms) | {t.platform for t in cfg.targets.values()}
        checks["profiles"] = {p:login_status(cfg,p) for p in sorted(platforms)}
        recovery={}
        for platform, status in checks["profiles"].items():
            if status!="profile_incompatible":
                continue
            try:
                with run_locks(cfg.checkout,platform):
                    if isolate_incompatible_profile(cfg,platform):
                        checks["profiles"][platform]="relogin_required"
                        recovery[platform]={"status":"isolated","next_action":f"media_watch login {platform}"}
                    else:
                        checks["profiles"][platform]=login_status(cfg,platform)
            except (OSError,RunBusy):
                recovery[platform]={"status":"isolation_deferred","next_action":"close_active_collector_and_rerun_doctor"}
        if recovery:
            checks["profile_recovery"]=recovery
        problems |= any(status in {"relogin_required","profile_incompatible","profile_unsafe"}
                        for status in checks["profiles"].values())
        problems |= bool(missing or changed) or checks["browser"]["status"] != "launch_verified"
    index = Path(db or layout.db)
    checks["index"] = {"status":"present_unverified" if index.is_file() else "missing",
                        "next_action":"run_media_watch_init" if not index.is_file() else None}
    problems |= not index.is_file()
    if index.is_file() and not zones:
        try:
            checks["sources"]=capabilities.inventory(Store(index),cfg)
            checks["index"]={"status":"ok"}
        except (OSError,ValueError,sqlite3.Error):
            checks["index"]={"status":"unavailable","next_action":"check_index_path_and_permissions"}
            problems=True
    if validate:
        if zones or checks["index"]["status"] in {"missing","unavailable"}:
            checks["keys"][validate]["status"] = "skipped_local_setup_incomplete"
        else:
            checks["keys"][validate].update(validate_key(Store(index),validate))
            problems |= checks["keys"][validate]["status"] != "verified"
    return {"status":"needs_attention" if problems else "ok","checks":checks,
            "mode":"one_guarded_api_probe" if validate else "offline_readiness","live_verified":False}


def validate_key(store, name):
    if name=="amap":
        from .amap import search
        result=search(store,"图书馆",region="北京",limit=1)
    elif name=="youtube":
        from .youtube import search
        result=search(store,"Python",limit=1)
    else:
        from .reddit_search import search
        result=search(store,"Python",limit=1)
    return {"status":"verified" if result["status"]=="ok" else result["status"],
            "reason":result.get("reason"),
            "next_action":None if result["status"]=="ok" else "review_provider_status_and_credentials"}


def classify(result):
    kind = result.get("failure_kind") or result.get("status")
    action = {"login_required":"run_media_watch_login", "platform_not_enabled":"enable_platform_in_collector_config",
              "paused":"review_platform_status_before_resuming", "rate_limited":"wait_until_eligible",
              "cooldown":"wait_until_eligible", "busy":"wait_for_the_existing_collector",
              "not_configured":"run_media_watch_doctor", "request_budget_reached":"use_a_narrower_probe",
              "guard_unavailable":"check_data_directory_permissions"}.get(kind,"run_media_watch_doctor")
    out = dict(result)
    if out.get("status") != "ok":
        if not out.get("reason"):
            out["reason"]=kind
        if not out.get("next_action"):
            out["next_action"]=action
    return out


def healthcheck(store, cfg, platform, query=None):
    if platform in KEYS:
        if query is None:
            source=capabilities.inventory(store)["official_apis"][platform]
            return {"platform":platform, "live_verified":False, **source}
        if platform=="amap":
            from .amap import search
            result=search(store,query,limit=1)
            count=len(result.get("items",[]))
            scope="one_poi_lookup_probe"
        else:
            if platform=="youtube":
                from .youtube import search
            else:
                from .reddit_search import search
            result=search(store,query,limit=1)
            count=len(result.get("candidates",[]))
            scope="one_live_ingestion_probe"
        accepted=result["status"]=="ok"
        return classify({"status":"ok" if accepted and count else "unverified_empty" if accepted else result["status"],
                         "platform":platform,"scope":scope,"provider_request_succeeded":accepted,
                         "sample_count":count,"live_verified":accepted and count>0,
                         **({"reason":"no_sample_returned","next_action":"choose_a_representative_query"}
                            if accepted and not count else {}),
                         **{k:result[k] for k in ("reason","retry_after_seconds","http_status") if k in result}})
    if not cfg:
        return classify({"status":"not_configured","platform":platform,"live_verified":False,
                         "reason":"collector_configuration_missing"})
    from .collect import live_search
    if query is None:
        return {"status":"unverified","platform":platform,"profile":login_status(cfg,platform),
                "live_verified":False,"next_action":"pass_query_to_run_one_guarded_live_ingestion_probe"}
    # Share the same quota, lock, and stop conditions as normal agent search.
    result=live_search(store,cfg,platform,query,1,False,None)
    observed=result.get("posts_observed",0)
    indexed=result.get("indexed_candidate_count",0)
    completed=result.get("status") in {"ok","partial"} and not result.get("reason")
    verified=completed and observed>0 and indexed>0
    summary={k:result[k] for k in ("reason","failure_kind","next_action","retry_after_seconds",
                                 "platform_httpx_budget","observed_platform_httpx_sends") if result.get(k) is not None}
    return classify({"status":"ok" if verified else "unverified_empty" if completed else result["status"],
                     "platform":platform,"scope":"one_live_ingestion_probe","live_verified":verified,
                     "posts_observed":observed,"indexed_candidates":indexed,**summary})
