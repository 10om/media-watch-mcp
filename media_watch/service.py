"""Per-user listener registration. Never installs a privileged system service."""
import hashlib
import http.client
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
from xml.etree import ElementTree as ET

from .onboarding import SetupError
from .platform_compat import WINDOWS


def _call(args):
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=25)
    except (OSError, subprocess.SubprocessError):
        raise SetupError("service_manager_unavailable","check_the_current_users_login_session") from None


def _checked(args):
    if _call(args).returncode:
        raise SetupError("service_manager_rejected_operation","inspect_the_current_users_service_manager")


def _service_id(layout):
    return "media-watch-" + hashlib.sha256(os.fsencode(layout.root)).hexdigest()[:12]


def _unit_arg(arg):
    if any(ord(c)<32 for c in arg):
        raise SetupError("invalid_service_path","use_paths_without_control_characters")
    return json.dumps(arg,ensure_ascii=False).replace("%","%%").replace("$","$$")


def _listener_up(port):
    connection=http.client.HTTPConnection("127.0.0.1",port,timeout=.6)
    session=None
    try:
        payload={"jsonrpc":"2.0","id":1,"method":"initialize",
                 "params":{"protocolVersion":"2025-03-26","capabilities":{},
                           "clientInfo":{"name":"media-watch-service-status","version":"1"}}}
        connection.request("POST","/mcp",json.dumps(payload),{
            "Accept":"application/json, text/event-stream","Content-Type":"application/json"})
        response=connection.getresponse()
        session=response.getheader("Mcp-Session-Id")
        if response.status!=200:
            return False
        if "text/event-stream" in response.getheader("Content-Type",""):
            value=None
            for _ in range(12):
                line=response.readline(16384)
                if not line:
                    break
                if line.startswith(b"data:"):
                    value=json.loads(line[5:])
                    break
        else:
            value=json.loads(response.read(16384))
        return isinstance(value,dict) and value.get("result",{}).get("serverInfo",{}).get("name")=="Media Watch"
    except (OSError,ValueError,AttributeError,http.client.HTTPException):
        return False
    finally:
        connection.close()
        if session:
            cleanup=http.client.HTTPConnection("127.0.0.1",port,timeout=.4)
            try:
                cleanup.request("DELETE","/mcp",headers={"Mcp-Session-Id":session})
                cleanup.getresponse().close()
            except (OSError,http.client.HTTPException):
                pass
            finally:
                cleanup.close()


def manage(layout, db, action, port, config=None):
    name = _service_id(layout)
    args = [str(Path(sys.executable).absolute()),"-I","-m","media_watch","--home",str(layout.root),
            "--db",str(db),"service","run","--port",str(port)]
    if config:
        args += ["--collector-config",str(Path(config).expanduser().resolve())]
    if action=="install":
        layout.root.mkdir(parents=True,exist_ok=True)
        if not Path(db).is_file():
            raise SetupError("index_missing","run_media_watch_init")
    if WINDOWS:
        clock = shutil.which("schtasks.exe")
        if not clock:
            raise SetupError("task_scheduler_unavailable","run_from_a_windows_desktop")
        base = [clock]
        query = base + ["/Query","/TN",name]
        if action=="install":
            import locale
            identities = subprocess.run(["whoami.exe"],capture_output=True,check=True,
                                        encoding=locale.getpreferredencoding(False),timeout=10)
            account = identities.stdout.strip()
            ns = "http://schemas.microsoft.com/windows/2004/02/mit/task"
            root=ET.Element("Task",xmlns=ns,version="1.2")
            trigger=ET.SubElement(ET.SubElement(root,"Triggers"),"LogonTrigger")
            ET.SubElement(trigger,"UserId").text=account
            principal=ET.SubElement(ET.SubElement(root,"Principals"),"Principal",id="MediaWatch")
            for key,val in (("UserId",account),("LogonType","InteractiveToken"),("RunLevel","LeastPrivilege")):
                ET.SubElement(principal,key).text=val
            settings=ET.SubElement(root,"Settings")
            for key,val in (("MultipleInstancesPolicy","IgnoreNew"),("DisallowStartIfOnBatteries","false"),
                            ("StopIfGoingOnBatteries","false"),("ExecutionTimeLimit","PT0S")):
                ET.SubElement(settings,key).text=val
            execute=ET.SubElement(ET.SubElement(root,"Actions",Context="MediaWatch"),"Exec")
            ET.SubElement(execute,"Command").text=args[0]
            ET.SubElement(execute,"Arguments").text=subprocess.list2cmdline(args[1:])
            ET.SubElement(execute,"WorkingDirectory").text=str(layout.root)
            task=layout.root/"scheduled-task.xml"
            ET.ElementTree(root).write(task,encoding="utf-16",xml_declaration=True)
            _checked(base+["/Create","/TN",name,"/XML",str(task),"/F"])
            _checked(base+["/Run","/TN",name])
        elif action=="remove":
            _call(base+["/End","/TN",name])
            _checked(base+["/Delete","/TN",name,"/F"])
        registered = _call(query).returncode == 0
        backend="windows_task_scheduler_on_logon"
    elif sys.platform=="darwin":
        unit = Path.home()/"Library/LaunchAgents"/(f"io.github.10om.{name}.plist")
        label = unit.stem
        domain = f"gui/{os.getuid()}"
        query = ["launchctl","print",f"{domain}/{label}"]
        if action=="install":
            unit.parent.mkdir(parents=True,exist_ok=True)
            if _call(query).returncode==0:
                _checked(["launchctl","bootout",f"{domain}/{label}"])
            unit.write_bytes(plistlib.dumps(dict(Label=label,ProgramArguments=args,RunAtLoad=True,
                                                  KeepAlive=True,WorkingDirectory=str(layout.root))))
            _checked(["launchctl","bootstrap",domain,str(unit)])
        elif action=="remove":
            if _call(query).returncode==0:
                _checked(["launchctl","bootout",f"{domain}/{label}"])
            unit.unlink(missing_ok=True)
        registered=_call(query).returncode==0
        backend="macos_launch_agent"
    elif sys.platform.startswith("linux"):
        unit = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home()/".config")/"systemd/user"/(name+".service")
        base = ["systemctl","--user"]
        if action=="install":
            unit.parent.mkdir(parents=True,exist_ok=True)
            unit.write_text("[Unit]\nDescription=Media Watch read-only MCP\n[Service]\nType=simple\n"
                            + "ExecStart="+" ".join(_unit_arg(a) for a in args)+"\n"
                            + "Restart=on-failure\nRestartSec=5\n[Install]\nWantedBy=default.target\n",
                            encoding="utf-8")
            _checked(base+["daemon-reload"])
            _checked(base+["enable",unit.name])
            _checked(base+["restart",unit.name])
        elif action=="remove":
            _checked(base+["disable","--now",unit.name])
            unit.unlink(missing_ok=True)
            _checked(base+["daemon-reload"])
        registered=unit.is_file() and _call(base+["is-enabled",unit.name]).returncode==0
        backend="systemd_user"
    else:
        raise SetupError("service_platform_unsupported","use_media_watch_serve")
    return {"status":"ok","action":action,"registered":registered,"backend":backend,
            "endpoint":f"http://127.0.0.1:{port}/mcp",
            "listener_verified":_listener_up(port) if action!="remove" else False,
            "scope":"read_only_mcp","desktop_login":"run_media_watch_login_in_an_interactive_desktop"}


def run(store, cfg, layout, port):
    import uvicorn
    from .server import make_server
    handler=RotatingFileHandler(layout.root/"service.log",maxBytes=1024*1024,backupCount=3,encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root=logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    try:
        uvicorn.run(make_server(store,cfg,http=True,host="127.0.0.1",port=port),
                    host="127.0.0.1",port=port,proxy_headers=False,access_log=False,
                    log_config=None)
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()
