"""Offline source discovery. Presence, eligibility, and fetched evidence are separate."""
import os
from pathlib import Path
import shutil
import sqlite3
import time

from .guard import health as collector_health
from .mediacrawler import PROFILES

KEYS = {
    "amap": ("AMAP_MAPS_API_KEY",),
    "youtube": ("MEDIA_WATCH_YOUTUBE_API_KEY",),
    "reddit": ("MEDIA_WATCH_REDDIT_ACCESS_TOKEN", "MEDIA_WATCH_REDDIT_USER_AGENT"),
}
API_SEARCH = ("youtube", "reddit")
MC_MEDIA = {"bili", "xhs", "dy", "ks", "wb"}


def configured(provider):
    return all(os.environ.get(key, "").strip() for key in KEYS[provider])


def _api_status(store, provider):
    if provider == "amap":
        from .amap import status
        return status(store)
    if provider == "youtube":
        from .youtube import status
        return status(store)
    from .reddit_guard import status
    return status(store)


def _lane(status, *, reason=None, next_action=None):
    return {"status":status, **({"reason":reason} if reason else {}),
            **({"next_action":next_action} if next_action else {})}


def _provider(store, provider):
    flags = {
        "youtube": {"keyword_search":True, "thread_comment_sample":True,
                    "topic_monitor":True, "thread_monitor":True},
        "reddit": {"keyword_search":True, "topic_monitor":True},
        "amap": {"place_lookup":True},
    }[provider]
    if not configured(provider):
        return {**_lane("not_configured", reason="provider_credentials_missing",
                        next_action=f"media_watch config set {provider}"),
                "credentials":"missing","capabilities":flags}
    try:
        state = _api_status(store, provider)
    except (sqlite3.Error, KeyError, OSError):
        state = _lane("local_state_unavailable", reason="could_not_read_provider_state",
                      next_action="media_watch doctor")
    if provider == "youtube" and state["status"] == "ready" and not state["search_available"]:
        state.update(_lane("search_rate_limited", reason="local_daily_search_limit"))
    return {**state, "status":"eligible_unverified" if state["status"]=="ready" else state["status"],
            "credentials":"present_unverified", "capabilities":flags}


def inventory(store, cfg=None, *, read_only=False):
    from .browser_observation import HOSTS
    enabled = (set(cfg.live_search_platforms) | set(cfg.detail_platforms) |
               {target.platform for target in cfg.targets.values()}) if cfg else set()
    checkout = bool(cfg and cfg.checkout and (Path(cfg.checkout)/"main.py").is_file()
                    and cfg.python and Path(cfg.python).is_file())
    guards = collector_health(cfg.checkout,cfg.limits,time.time(),enabled) if enabled and checkout else {}
    mc = {}
    for platform in PROFILES:
        native = platform in enabled
        search = bool(native and platform in cfg.live_search_platforms)
        detail = bool(native and platform in cfg.detail_platforms)
        features = {
            "keyword_search":search,"topic_monitor":search,"creator_monitor":search,
            "known_post_detail":detail,"detail_requires_access_parameters":detail and platform=="xhs",
            "thread_comment_sample":detail or (search and platform=="xhs"),
            "thread_monitor":detail and platform!="xhs",
            "media_retention_path":platform in MC_MEDIA and (detail or (search and platform=="xhs")),
        }
        row = {"capabilities":features}
        memo = guards.get(platform,{})
        last = memo.get("latest") or {}
        if not native:
            row.update(_lane("not_configured", reason="collector_platform_not_enabled",
                             next_action="media_watch init"))
        elif not checkout:
            row.update(_lane("setup_incomplete", reason="collector_runtime_missing",
                             next_action="media_watch doctor"))
        else:
            from .collect import login_status
            profile = login_status(cfg,platform)
            row["profile"] = profile
            if guards.get("guard_status")=="unavailable":
                row.update(_lane("local_state_unavailable",reason="request_guard_unavailable",
                                 next_action="media_watch doctor"))
            elif memo.get("next_run",{}).get("status") not in {None,"eligible"}:
                row.update(memo["next_run"])
            elif profile=="profile_unsafe":
                row.update(_lane("setup_incomplete",reason="profile_unsafe",
                                 next_action="check_profile_path_and_permissions"))
            elif profile=="profile_incompatible" or cfg.require_saved_login and profile=="profile_missing":
                row.update(_lane("login_required",reason="relogin_required" if profile=="profile_incompatible"
                                 else "saved_browser_profile_missing",
                                 next_action=f"media_watch login {platform}"))
            else:
                row.update(_lane("eligible_unverified", reason="next_request_not_yet_verified"))
            row["last_attempt"] = last or None
        mc[platform]=row
    apis={p:_provider(store,p) for p in KEYS}
    # Configuration selects a source. The actual connector must still enforce live
    # eligibility and retain pause/rate-limit diagnostics in research results.
    return {"scope":"offline_connector_inventory","network_requests":0,
            "tool_mode":"read_only" if read_only else "local_writable",
            "monitor_execution":"runs_saved_research_jobs_only" if read_only else "while_stdio_server_is_running",
            "collectors":mc,"official_apis":apis,
            "reddit_atom":{"status":"configured_unverified" if cfg and cfg.reddit_communities else "not_configured",
                           "capabilities":{"community_monitor":True,"sitewide_search":False},
                           "communities":list(cfg.reddit_communities) if cfg else []},
            "browser_observations":{"status":"import_available" if not read_only else "import_requires_writable_mcp",
                                    "requires_agent_browser":True,"scheduled_collection":False,
                                    "accepted_platforms":sorted(HOSTS)},
            "local_media":{"ffmpeg":bool(shutil.which("ffmpeg")),"ffprobe":bool(shutil.which("ffprobe")),
                           "whisper_configured":bool(cfg and cfg.speech and
                              all(Path(path).is_file() for path in cfg.speech.values()))}}
