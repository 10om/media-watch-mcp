"""Local deployment entry points. Network feed targets are never set by MCP."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
from time import monotonic, sleep
from typing import Literal, Optional

from pydantic import Field, ValidationError, model_validator

from . import __version__
from .capabilities import KEYS as API_PROVIDERS
from .captions import write_captions
from .feeds import MAX_INPUT, https_get, parse_feed
from .mediacrawler import PROFILES, import_export
from .models import Batch, Record
from .open_sources import REPO_PATTERN
from .store import Store

MAX_FILE=32*1024*1024


class Target(Record):
    source: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    kind: Literal["json","feed","mediacrawler","github-releases"]
    source_kind: Literal["social_ugc","official_blog","vendor_blog","news","release_feed","web_reference"] | None = None
    allow_non_social: bool = False
    file: Optional[str]=None
    url: Optional[str]=None
    repository: Optional[str]=Field(None,pattern=REPO_PATTERN)
    platform: Optional[Literal["xhs","dy","bili","zhihu","ks","wb","tieba"]]=None
    comments_file: Optional[str]=None
    interval_seconds: int=Field(default=900,ge=30,le=86400)

    @model_validator(mode="after")
    def parameters(self):
        if self.kind == "feed" and self.source_kind is None:
            raise ValueError("declare source_kind for feed targets")
        if self.kind == "github-releases" and self.source_kind not in {None, "release_feed"}:
            raise ValueError("GitHub releases are release_feed")
        if self.kind == "mediacrawler" and self.source_kind not in {None, "social_ugc"}:
            raise ValueError("MediaCrawler exports are social_ugc")
        if self.kind=="github-releases":
            if (not self.repository or self.repository.split("/")[-1] in {".",".."} or self.url is not None
                    or self.file is not None or self.interval_seconds<3600 or not self.source.startswith("github-")):
                raise ValueError("GitHub release targets need an owner/name, a github- source and at least one hour between polls")
        elif self.repository is not None:
            raise ValueError("repository is only for GitHub release targets")
        if self.kind=="feed" and (not self.url or self.file is not None):
            raise ValueError("feed requires a URL")
        if self.kind in {"json","mediacrawler"} and (not self.file or self.url is not None):
            raise ValueError("local imports require a file")
        if self.kind=="mediacrawler" and (not self.platform or self.source!="mediacrawler-"+self.platform):
            raise ValueError("MediaCrawler requires platform and matching source name")
        if self.kind!="mediacrawler" and (self.platform or self.comments_file):
            raise ValueError("platform/comments_file are only for MediaCrawler")
        return self

    @property
    def classification(self):
        return "release_feed" if self.kind == "github-releases" else self.source_kind


class PollerConfig(Record):
    targets: list[Target] = Field(min_length=1,max_length=100)

    @model_validator(mode="after")
    def unique(self):
        if len({t.source for t in self.targets})!=len(self.targets):
            raise ValueError("source names must be unique")
        repos=[t.repository.lower() for t in self.targets if t.repository]
        if len(repos)>10 or len(repos)!=len(set(repos)):
            raise ValueError("configure up to ten unique GitHub release targets")
        return self


def read_bytes(path,size=MAX_FILE):
    with Path(path).open("rb") as stream:
        data=stream.read(size+1)
    if len(data)>size:
        raise ValueError("input exceeds size limit")
    return data


def read_export(path):
    raw=read_bytes(path)
    if Path(path).suffix.lower()==".jsonl":
        return [json.loads(line) for line in raw.splitlines() if line.strip()]
    return json.loads(raw)


def poll_once(store,target,base):
    if target.classification not in {None,"social_ugc"} and not target.allow_non_social:
        return {"status":"skipped","source":target.source,"reason":"non_social_opt_in_required"}
    if target.kind=="github-releases":
        from .open_sources import poll_github
        return poll_github(store,target.source,target.repository,target.interval_seconds)
    try:
        if target.kind=="feed":
            batch=parse_feed(target.source,https_get(target.url))
        elif target.kind=="mediacrawler":
            batch=import_export(target.platform,read_export(base / target.file),
                                 read_export(base / target.comments_file) if target.comments_file else None)
        else:
            batch=Batch.model_validate_json(read_bytes(base / target.file))
            if batch.source!=target.source:
                raise ValueError("batch source does not match configured source")
        return store.ingest(batch,source_kind=target.classification)
    except (ValidationError, ValueError, OSError, SyntaxError) as exc:
        code="source_read_failed" if isinstance(exc,OSError) else "invalid_source_data"
        store.failed(target.source,code)
        return {"status":"failed","source":target.source,"error":code}


def poll(store,config_path,once):
    path=Path(config_path).resolve()
    cfg=PollerConfig.model_validate_json(read_bytes(path,MAX_INPUT))
    for target in cfg.targets:
        try:
            store.register_schedule(target.source,target.interval_seconds,target.classification)
        except sqlite3.Error:
            print(json.dumps({"status":"failed","source":target.source,"error":"database_unavailable"}),flush=True)
    due={target.source:0 for target in cfg.targets}
    success=True
    while True:
        for target in cfg.targets:
            if monotonic()>=due[target.source]:
                try:
                    result=poll_once(store,target,path.parent)
                except sqlite3.Error:
                    result={"status":"failed","source":target.source,"error":"database_unavailable"}
                print(json.dumps(result,ensure_ascii=False),flush=True)
                success &= result["status"] in {"ok","skipped"}
                due[target.source]=monotonic()+target.interval_seconds
        if once:
            return 0 if success else 1
        sleep(max(0.1,min(due.values())-monotonic()))


def main():
    os.umask(0o077)
    if sys.stdout and hasattr(sys.stdout,"reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p=argparse.ArgumentParser(prog="media_watch")
    p.add_argument("--version",action="version",version=f"Media Watch MCP {__version__}")
    p.add_argument("--db",default=os.environ.get("MEDIA_WATCH_DB"))
    p.add_argument("--home",help="managed data directory (or MEDIA_WATCH_HOME)")
    cmd=p.add_subparsers(dest="command",required=True)
    serve=cmd.add_parser("serve",help="serve MCP over stdio or loopback HTTP (read-only by default)")
    serve.add_argument("--collector-config")
    serve.add_argument("--transport",choices=("stdio","streamable-http"),default="stdio")
    serve.add_argument("--host",default="127.0.0.1")
    serve.add_argument("--port",type=int,default=8000)
    crawler=cmd.add_parser("collect",help="run one locally configured MediaCrawler target")
    crawler.add_argument("config_or_target",help="target name, or a legacy collector config path followed by the target name")
    crawler.add_argument("target",nargs="?")
    crawler.add_argument("--collector-config")
    login_cmd=cmd.add_parser("login-platform",help="open the normal login screen and save one platform's session")
    login_cmd.add_argument("config")
    login_cmd.add_argument("platform",choices=PROFILES)
    resume=cmd.add_parser("resume-platform",help="locally clear a platform pause after checking the account")
    resume.add_argument("config")
    resume.add_argument("platform",choices=PROFILES)
    cmd.add_parser("resume-youtube",help="clear YouTube API pause after checking the API refusal")
    cmd.add_parser("resume-amap",help="clear AMap API pause after checking the API refusal")
    cmd.add_parser("resume-reddit-api",help="clear Reddit API pause after checking the API refusal")
    worker=cmd.add_parser("watch-collector",help="periodically refresh locally configured targets")
    worker.add_argument("config")
    worker.add_argument("targets",nargs="+")
    worker.add_argument("--interval-seconds",type=int,default=3600)
    evidence_worker=cmd.add_parser("bili-research-worker",help="process persisted Bilibili search and evidence jobs")
    evidence_worker.add_argument("config")
    evidence_worker.add_argument("--once",action="store_true")
    research_worker=cmd.add_parser("research-worker",help="run persisted research and monitor jobs independently of Hermes")
    research_worker.add_argument("config",nargs="?",help="optional collector config; defaults to the managed config when present")
    research_worker.add_argument("--once",action="store_true")
    demo=cmd.add_parser("reddit-demo",aliases=["reddit-sample"],
                        help="import the fictional demo feed or sample a configured public community feed")
    mode=demo.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture")
    mode.add_argument("--config")
    demo.add_argument("--community",default="Python")
    attachment=cmd.add_parser("attach-file",help="add a local, authorized attachment to an indexed post")
    attachment.add_argument("item_ref")
    attachment.add_argument("file")
    attachment.add_argument("--collector-config")
    purge=cmd.add_parser("purge-media",help="remove old files from the local media vault (does not delete captions)")
    purge.add_argument("--older-than",type=int,required=True,metavar="DAYS")
    retention=cmd.add_parser("prune",help="preview bounded retention cleanup of old jobs, events and revisions")
    retention.add_argument("--older-than",type=int,default=90,metavar="DAYS")
    retention.add_argument("--limit",type=int,default=500)
    retention.add_argument("--apply",action="store_true")
    inp=cmd.add_parser("ingest",help="import a locally authorized normalized JSON batch")
    inp.add_argument("file")
    mc=cmd.add_parser("import-mediacrawler",help="normalize candidate MediaCrawler JSON exports")
    mc.add_argument("platform",choices=PROFILES)
    mc.add_argument("contents")
    mc.add_argument("--comments")
    reach=cmd.add_parser("import-agent-reach",help="import a locally saved Agent-Reach v1 JSON result; never runs a browser")
    reach.add_argument("file")
    reach.add_argument("--target",help="direct post URL, required for read and comments")
    web=cmd.add_parser("import-web-observations",help="import public web excerpts from a local JSON capture")
    web.add_argument("file")
    captions=cmd.add_parser("attach-captions",help="import a local SRT/WebVTT file for an existing asset")
    captions.add_argument("source")
    captions.add_argument("native_id")
    captions.add_argument("asset_id")
    captions.add_argument("file")
    captions.add_argument("--origin",choices=("caption","asr","translation"),default="caption")
    captions.add_argument("--offset-ms",type=int,default=0)
    captions.add_argument("--source-url")
    captions.add_argument("--platform-caption",action="store_true")
    speech=cmd.add_parser("transcribe",help="run local Whisper on a retained video segment")
    speech.add_argument("source")
    speech.add_argument("native_id")
    speech.add_argument("asset_id")
    speech.add_argument("--whisper",required=True,help="path to the locally installed Whisper CLI")
    speech.add_argument("--model",required=True,help="path to local Whisper .pt weights")
    speech.add_argument("--start",type=int,default=0,help="segment start in seconds")
    speech.add_argument("--seconds",type=int,default=60,help="segment duration, 1 to 300 seconds")
    speech.add_argument("--language",help="optional language code, e.g. zh")
    config=cmd.add_parser("poll",help="poll locally configured feeds, public GitHub releases or JSON files")
    config.add_argument("config")
    config.add_argument("--once",action="store_true")
    cmd.add_parser("resume-github-releases",help="clear a GitHub release poll pause after review")
    init_cmd=cmd.add_parser("init",help="initialize managed paths and install the optional collector")
    init_cmd.add_argument("--index-only",action="store_true",help="create a local index without network access")
    doctor_cmd=cmd.add_parser("doctor",help="check local setup and, optionally, verify one API key")
    doctor_cmd.add_argument("--index-only",action="store_true")
    doctor_cmd.add_argument("--validate-key",choices=("amap","youtube","reddit"))
    doctor_cmd.add_argument("--collector-config")
    doctor_cmd.add_argument("--port",type=int,default=8000)
    login_managed=cmd.add_parser("login",help="verify a site session in the normal platform browser")
    login_managed.add_argument("platform",choices=PROFILES)
    login_managed.add_argument("--collector-config")
    health=cmd.add_parser("healthcheck",help="run one guarded ingestion probe, or check local profile only")
    health.add_argument("platform",choices=(*PROFILES,*API_PROVIDERS))
    health.add_argument("--collector-config")
    health.add_argument("--query")
    health.add_argument("--offline",action="store_true")
    mcp_config=cmd.add_parser("mcp-config",help="print client configuration for the local writable stdio MCP")
    mcp_config.add_argument("--collector-config")
    mcp_config.add_argument("--client",choices=("mcp","hermes"),default="mcp")
    cmd.add_parser("demo",help="seed one clearly labeled fictional example without network access")
    service_cmd=cmd.add_parser("service",help="register or manage the per-user read-only MCP listener")
    service_cmd.add_argument("action",choices=("install","status","remove","run"))
    service_cmd.add_argument("--collector-config")
    service_cmd.add_argument("--port",type=int,default=8000)
    login_ui=cmd.add_parser("login-web",help="open a separate loopback-only account management page")
    login_ui.add_argument("--collector-config")
    login_ui.add_argument("--port",type=int,default=18893)
    data_ui=cmd.add_parser("data-web",help="browse a local index without write access")
    data_ui.add_argument("--port",type=int,default=18894)
    query_cmd=cmd.add_parser("query",help="export local search results as JSON; never makes network calls")
    query_cmd.add_argument("query")
    query_cmd.add_argument("--source",action="append",default=[])
    query_cmd.add_argument("--limit",type=int,default=20,choices=range(1,101),metavar="1–100")
    query_cmd.add_argument("--sort",choices=("recent","oldest","relevance"),default="relevance")
    query_cmd.add_argument("--cursor")
    query_cmd.add_argument("--include-non-social",action="store_true")
    credentials=cmd.add_parser("config",help="manage local API keys without putting secrets in the command line")
    credentials.add_argument("action",choices=("set","remove"))
    credentials.add_argument("provider",choices=("amap","youtube","reddit"))
    human=cmd.add_parser("tag-human",help="add one human override for a rubric and current item hash")
    human.add_argument("rubric")
    human.add_argument("file",help="path to assessment JSON (include origin=human)")
    backfill=cmd.add_parser("tag-backfill",help="export evidence samples or apply external agent assessments")
    backfill.add_argument("action",choices=("export","apply"))
    backfill.add_argument("rubric")
    backfill.add_argument("model")
    backfill.add_argument("--before",type=int)
    backfill.add_argument("--limit",type=int,choices=range(1,21),default=20,metavar="1–20")
    backfill.add_argument("--file",help="JSON array of up to 20 agent assessments for apply")
    args=p.parse_args()
    from . import onboarding as setup
    layout=setup.Layout.local(args.home)
    legacy_db=Path(".state/media.sqlite3")
    managed_commands={"init","doctor","login","login-web","healthcheck","service","mcp-config"}
    managed_collect=args.command=="collect" and args.target is None
    explicit_home=args.home or os.environ.get("MEDIA_WATCH_HOME")
    args.db=Path(args.db or (layout.db if explicit_home or managed_collect or args.command in managed_commands or
                             (layout.db.is_file() and not legacy_db.is_file()) else legacy_db)).expanduser().resolve()
    def output(result):
        print(json.dumps(result,ensure_ascii=False),flush=True)
        return 0 if result.get("status","ok")=="ok" else 1
    try:
        if args.command=="config":
            from .credentials import configure
            return output(configure(layout,args.provider,args.action))
        if args.command=="mcp-config":
            return output(setup.mcp_config(layout,args.db,args.collector_config,client=args.client))
        if args.command in {"serve","service","research-worker","doctor","healthcheck","login-web","collect"}:
            from .credentials import inject
            try:
                inject(layout)
            except setup.SetupError as exc:
                if args.command=="doctor":
                    result=setup.doctor(layout,db=args.db,config=args.collector_config,port=args.port,
                                        index_only=args.index_only)
                    result["checks"]["credential_store"]=exc.result()
                    result["status"]="needs_attention"
                    return output(result)
                raise
        if hasattr(args,"port") and not 1<=args.port<=65535:
            raise setup.SetupError("invalid_port","choose_a_port_between_1_and_65535")
        if args.command=="data-web":
            from .data_web import serve
            if not args.db.is_file():
                raise setup.SetupError("index_missing","select_an_existing_database_with_db")
            serve(args.db,args.port)
            return 0
        if args.command=="doctor":
            return output(setup.doctor(layout,db=args.db,config=args.collector_config,port=args.port,
                                       index_only=args.index_only,validate=args.validate_key))
        if args.command=="init":
            return output(setup.init(layout,db=args.db,index_only=args.index_only))
        if args.command in {"serve","collect","login","login-web","login-platform","healthcheck","service","watch-collector",
                            "research-worker","bili-research-worker"}:
            setup.startup_check()
        if args.command=="service" and args.action!="run":
            from .service import manage
            if args.action=="install":
                setup.load_config(layout,args.collector_config,required=bool(args.collector_config))
            return output(manage(layout,args.db,args.action,args.port,args.collector_config))
        store=Store(args.db)
        if args.command=="serve":
            from .server import make_server
            collector=(setup.load_config(layout,args.collector_config,required=bool(args.collector_config))
                       if args.collector_config or explicit_home or args.db==layout.db else None)
            if args.transport=="stdio":
                make_server(store,collector).run(transport="stdio")
            else:
                import uvicorn
                uvicorn.run(make_server(store,collector,http=True,host=args.host,port=args.port),
                            host=args.host,port=args.port,proxy_headers=False,access_log=False)
        elif args.command in {"login","healthcheck"}:
            from .collect import login
            if args.command=="healthcheck":
                is_api=args.platform in setup.KEYS
                cfg=(None if is_api else
                     setup.load_config(layout,args.collector_config,required=bool(args.collector_config)))
                query=args.query or ("Python" if args.platform in {"youtube","reddit"} else "图书馆")
                return output(setup.healthcheck(store,cfg,args.platform,None if args.offline else query))
            cfg=setup.load_config(layout,args.collector_config)
            print(f"Complete the site's normal login in the browser: {args.platform}",file=sys.stderr,flush=True)
            return output(setup.classify(login(store,cfg,args.platform)))
        elif args.command=="login-web":
            from .accounts import serve
            serve(store,setup.load_config(layout,args.collector_config,required=bool(args.collector_config)),args.port)
        elif args.command=="service":
            from .service import run
            run(store,setup.load_config(layout,args.collector_config,required=bool(args.collector_config)),
                layout,args.port)
        elif args.command=="tag-human":
            from pydantic import TypeAdapter
            from .tags import Assessment, Rubric, put_tags
            entry=Assessment.model_validate_json(read_bytes(args.file,64*1024))
            if entry.origin!="human":
                raise setup.SetupError("invalid_tag_origin","set_origin_human_in_the_assessment")
            return output(put_tags(store,TypeAdapter(Rubric).validate_python(args.rubric),"human",[entry]))
        elif args.command=="tag-backfill":
            from .tags import backfill
            if args.action=="export" and args.file or args.action=="apply" and (not args.file or args.before is not None):
                p.error("export takes --before/--limit; apply requires --file")
            return output(backfill(store,args.rubric,args.model,args.limit,args.before,
                                   read_bytes(args.file,256*1024) if args.file else None))
        elif args.command=="query":
            from .server import DEFAULT_SECTIONS
            return output(store.search(args.query,sorted(set(args.source)),sorted(DEFAULT_SECTIONS),
                                       None,args.limit,args.cursor,sort=args.sort,include_non_social=args.include_non_social))
        elif args.command=="resume-youtube":
            with store.connect(write=True) as db:
                db.execute('CREATE TABLE IF NOT EXISTS youtube_control(id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL DEFAULT 0)')
                db.execute('INSERT OR REPLACE INTO youtube_control VALUES (1,0)')
            print(json.dumps({'status':'resumed','source':'youtube'}))
        elif args.command=="resume-amap":
            with store.connect(write=True) as db:
                db.execute('CREATE TABLE IF NOT EXISTS amap_control(id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL)')
                db.execute('INSERT OR REPLACE INTO amap_control VALUES (1,0)')
            print(json.dumps({'status':'resumed','source':'amap'}))
        elif args.command=="resume-reddit-api":
            from .reddit_guard import resume
            print(json.dumps(resume(store)))
        elif args.command=="attach-file":
            from .media import attach_file
            from .collect import Config
            policy=Config.load(args.collector_config).media if args.collector_config else None
            result=attach_file(store,args.item_ref,args.file,vault_cap=policy.vault_cap_bytes if policy else None)
            print(json.dumps(result,ensure_ascii=False),flush=True)
            return 0 if result["status"]=="ok" else 1
        elif args.command=="purge-media":
            from .media import purge_media
            print(json.dumps(purge_media(store,args.older_than),ensure_ascii=False),flush=True)
        elif args.command in ("reddit-demo","reddit-sample"):
            from . import reddit
            community=reddit.community_name(args.community)
            if args.fixture:
                result=store.ingest(reddit.batch_for(community,read_bytes(args.fixture),demo=True))
                result.update(scope="offline_fixture",live_verified=False)
            elif args.config:
                from .collect import Config
                cfg=Config.load(args.config)
                if community not in {x.lower() for x in cfg.reddit_communities}:
                    raise ValueError("configure the Reddit community first")
                from . import research
                result=research.reddit_sample(store,community)
            print(json.dumps(result,ensure_ascii=False),flush=True)
            return 0 if result["status"]=="ok" else 1
        elif args.command=="research-worker":
            from .research import step
            cfg=setup.load_config(layout,args.config,required=bool(args.config))
            while True:
                try:
                    step(store,cfg)
                except Exception as exc:
                    print("Worker iteration failed:",type(exc).__name__,file=sys.stderr,flush=True)
                    if args.once:
                        return 1
                if args.once:
                    break
                sleep(2)
        elif args.command=="bili-research-worker":
            from .bili_jobs import step
            from .collect import Config
            cfg=Config.load(args.config)
            if "bili" not in cfg.detail_platforms and "bili" not in cfg.live_search_platforms:
                raise ValueError("enable bili in detail_platforms or live_search_platforms first")
            while True:
                try:
                    step(store,cfg)
                except Exception as exc:
                    print("Worker iteration failed:",type(exc).__name__,file=sys.stderr,flush=True)
                    if args.once:
                        return 1
                if args.once:
                    break
                sleep(5)
        elif args.command in ("collect","watch-collector","resume-platform","login-platform"):
            from .collect import Config, collect, login, resume_platform
            if args.command=="collect":
                if args.target is not None and args.collector_config:
                    raise setup.SetupError("multiple_collector_configs","use_collect_target_with_collector_config_option")
                override=args.config_or_target if args.target is not None else args.collector_config
                cfg=setup.load_config(layout,override)
                target=args.target or args.config_or_target
            else:
                cfg=Config.load(args.config)
            if args.command=="login-platform":
                print(f"Complete the site's normal login in the browser: {args.platform}",file=sys.stderr,flush=True)
                result=login(store,cfg,args.platform)
                print(json.dumps(result,ensure_ascii=False),flush=True)
                return 0 if result["status"]=="ok" else 1
            if args.command=="resume-platform":
                print(json.dumps(resume_platform(cfg,args.platform),ensure_ascii=False),flush=True)
                return 0
            if args.command=="collect":
                result=collect(store,cfg,target)
                if result.get("reason") or result.get("status") not in {"ok","partial"}:
                    result=setup.classify(result)
                print(json.dumps(result,ensure_ascii=False),flush=True)
                return 0 if "posts_observed" in result else 1
            if not 3600<=args.interval_seconds<=86400 or len(args.targets)>3:
                raise ValueError("watch one to three configured targets at intervals of 1 to 24 hours")
            if len(set(args.targets))!=len(args.targets) or any(k not in cfg.targets for k in args.targets):
                raise ValueError("unknown or repeated watch target")
            while True:
                for i,target in enumerate(args.targets):
                    if i:
                        sleep(300)
                    print(json.dumps(collect(store,cfg,target,background=True),ensure_ascii=False),flush=True)
                sleep(args.interval_seconds)
        elif args.command=="demo":
            return output(setup.demo(store))
        elif args.command=="poll":
            return poll(store,args.config,args.once)
        elif args.command=="resume-github-releases":
            from .open_sources import resume_github
            return output(resume_github(store))
        elif args.command=="import-web-observations":
            from .open_sources import Capture, import_observations
            capture=Capture.model_validate_json(read_bytes(args.file,1024*1024))
            return output(import_observations(store,capture.observations,capture.origin,capture.query))
        elif args.command=="prune":
            from .maintenance import prune
            print(json.dumps(prune(store,days=args.older_than,limit=args.limit,apply=args.apply),ensure_ascii=False))
        elif args.command=="ingest":
            out=store.ingest(Batch.model_validate_json(read_bytes(args.file)))
            print(json.dumps(out,ensure_ascii=False))
        elif args.command=="attach-captions":
            updated=write_captions(store,args.source,args.native_id,read_bytes(args.file,MAX_INPUT),args.asset_id,
                                   args.origin,args.offset_ms,source_url=args.source_url,
                                   platform_caption=args.platform_caption)
            print(json.dumps(updated,ensure_ascii=False))
        elif args.command=="transcribe":
            from .speech import transcribe
            updated=transcribe(store,args.source,args.native_id,args.asset_id,args.model,
                               args.whisper,args.start,args.seconds,args.language)
            print(json.dumps(updated,ensure_ascii=False))
        elif args.command=="import-mediacrawler":
            out=store.ingest(import_export(args.platform,read_export(args.contents),
                read_export(args.comments) if args.comments else None))
            print(json.dumps(out,ensure_ascii=False))
        elif args.command=="import-agent-reach":
            from .agent_reach import import_result
            out=import_result(store,json.loads(read_bytes(args.file)),args.target)
            print(json.dumps(out,ensure_ascii=False))
    except setup.SetupError as exc:
        print(json.dumps(exc.result(),ensure_ascii=False),file=sys.stderr)
        return 1
    except (ValidationError,ValueError,OSError,sqlite3.Error) as exc:
        if args.command in managed_commands|{"config","collect"}:
            reason=("database_unavailable" if isinstance(exc,sqlite3.Error) else
                    "invalid_configuration" if isinstance(exc,ValueError) else "local_setup_io_error")
            print(json.dumps(setup.SetupError(reason,"check_local_paths_and_run_media_watch_doctor").result()),
                  file=sys.stderr)
            return 1
        if isinstance(exc,ValidationError):
            for error in exc.errors(include_input=False,include_url=False,include_context=False)[:8]:
                print("Invalid input:",error["loc"],error["type"],file=sys.stderr)
        elif isinstance(exc,sqlite3.Error):
            print("Operation failed: database unavailable",file=sys.stderr)
        else:
            print("Operation failed:",str(exc),file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__=="__main__":
    raise SystemExit(main())
