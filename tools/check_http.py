"""Exercise the production HTTP ASGI app with synthetic upstream and preview only.

Run from the project root: python -m tools.check_http --seconds 1800
No external site or live database is accessed.
"""
import argparse
from functools import partial
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import anyio
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from media_watch import collect, research
from media_watch.store import Store


def fixture_server(path, port):
    from mcp.types import TextContent
    import uvicorn
    from media_watch import preview
    from media_watch.server import make_server

    def slow_preview(*args):
        time.sleep(3)
        return [TextContent(type="text",text="synthetic retained frame")]

    preview.preview=slow_preview
    research._cached_execute=lambda *args: {"status":"ok","posts_observed":0,"items":[]}
    config=collect.Config(checkout=str(Path(path).parent),python=sys.executable,live_search_platforms=["bili"])
    uvicorn.run(make_server(Store(path),config,http=True,port=port),host="127.0.0.1",port=port,
                log_level="warning",access_log=False)


async def exercise(store, ident, port, duration):
    url=f"http://127.0.0.1:{port}/mcp"
    # A lease expired before clients connect. ASGI startup must own the worker.
    with anyio.fail_after(15):
        while not (entry:=research.monitors(store)[0])["last_success_at"]:
            await anyio.sleep(.2)
    assert entry["last_run_at"] is not None
    started=time.monotonic()
    stats={"queries":0,"previews":0,"max_query_seconds":0,"worker_no_clients":True}
    async with streamable_http_client(url) as (read_a,write_a,_), streamable_http_client(url) as (read_b,write_b,_):
        async with ClientSession(read_a,write_a) as a, ClientSession(read_b,write_b) as b:
            await a.initialize()
            await b.initialize()
            from media_watch.server import READ_ONLY_TOOLS
            assert {t.name for t in (await a.list_tools()).tools}==READ_ONLY_TOOLS
            catalog=(await a.call_tool("get_capabilities",{})).structuredContent
            assert set(catalog["tool_names"])==READ_ONLY_TOOLS
            assert catalog["readiness"]["tool_mode"]=="read_only"
            assert catalog["available_source_tools"]["x"]==catalog["available_source_tools"]["open_web"]==[]
            denied=await a.call_tool("start_research",{"plan":{"question":"blocked"}})
            assert denied.isError
            routes=await a.call_tool("get_source_routes",{"task":"search"})
            assert not routes.isError
            assert "import_web_observations" not in routes.structuredContent["routes"]["search"]["tools"]
            assert (await a.call_tool("import_web_observations",{})).isError
            current=await a.call_tool("get_monitor_events",{"monitor_id":ident})
            assert current.structuredContent["events"][-1]["kind"]=="baseline_established"
            event_cursor=current.structuredContent["next_cursor"]
            with store.connect(write=True) as db:
                db.execute("UPDATE research_monitors SET next_at=0 WHERE id=?",(ident,))

            async def previews():
                while stats["previews"]==0 or time.monotonic()-started<duration:
                    with anyio.fail_after(10):
                        result=await a.call_tool("preview_media",{"item_ref":"a"*64,"evidence_id":"file-demo"})
                        assert not result.isError
                        assert result.content[0].text=="synthetic retained frame"
                    stats["previews"]+=1
                    await anyio.sleep(1)

            async def queries():
                while stats["queries"]<4 or time.monotonic()-started<duration:
                    before=time.monotonic()
                    with anyio.fail_after(2):
                        await b.send_ping()
                        result=await b.call_tool("search",{"query":"example"})
                    assert result.structuredContent["status"]=="ok"
                    stats["queries"]+=1
                    stats["max_query_seconds"]=max(stats["max_query_seconds"],time.monotonic()-before)
                    if stats["queries"]%120==0:
                        print(json.dumps(stats),flush=True)
                    await anyio.sleep(.5)

            async with anyio.create_task_group() as tg:
                tg.start_soon(previews)
                tg.start_soon(queries)
            delta=await b.call_tool("get_monitor_events",{"monitor_id":ident,"cursor":event_cursor})
            assert [x["kind"] for x in delta.structuredContent["events"]]==["no_changes_in_sample"]
    print(json.dumps({**stats,"seconds":round(time.monotonic()-started,2)}),flush=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--seconds",type=int,default=5)
    parser.add_argument("--serve",nargs=2,help=argparse.SUPPRESS)
    args=parser.parse_args()
    if args.serve:
        return fixture_server(args.serve[0],int(args.serve[1]))
    with TemporaryDirectory() as temp:
        store=Store(Path(temp)/"index.sqlite3")
        cfg=collect.Config(checkout=temp,python=sys.executable,live_search_platforms=["bili"])
        ident=research.monitor(store,cfg,platform="bili",creator="123")["monitor_id"]
        current=time.time()
        research._cycles(store,current)
        research._claim(store,current)
        with store.connect(write=True) as db:
            db.execute("UPDATE research_tasks SET due=0 WHERE status='running'")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        proc=subprocess.Popen([sys.executable,"-E","-m","tools.check_http","--serve",str(store.path),str(port)])
        try:
            anyio.run(partial(exercise,store,ident,port,args.seconds))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


if __name__=="__main__":
    main()
