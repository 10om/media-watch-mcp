"""Persistent per-platform limits and shared concurrency slots for MC."""
from contextlib import ExitStack, contextmanager
from . import platform_compat as fcntl
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from typing import Literal, Optional

from pydantic import Field, model_validator

from .models import Record

CONCURRENT_PLATFORMS=2
PLATFORM_RATE_LIMIT_FLOOR=900
FAILURE_BACKOFF_CAP=3600


class RunBusy(BlockingIOError):
    pass


class Limits(Record):
    min_platform_interval_seconds: int=Field(default=180,ge=120,le=86400)
    max_platform_runs_per_hour: int=Field(default=3,ge=1,le=4)
    max_platform_runs_per_day: int=Field(default=12,ge=1,le=20)
    max_httpx_requests_per_run: int=Field(default=18,ge=6,le=30)
    allow_background_on_single_slot: bool=False
    min_bili_httpx_interval_seconds: float=Field(default=1,ge=0.5,le=5)
    adaptive_bili_pacing: bool=True
    failure_cooldown_seconds: int=Field(default=900,ge=300,le=86400)

    @model_validator(mode="before")
    @classmethod
    def discard_retired_shared_limits(cls,value):
        # Existing collector.json files still load; obsolete settings are
        # never applied or included in the advertised collection_limits.
        if isinstance(value,dict):
            return {k:v for k,v in value.items() if k not in
                    {"max_shared_runs_per_hour","max_shared_runs_per_day"}}
        return value


class RunLog(Record):
    platform: str
    mode: Literal["search","detail","creator"]
    phase: Literal["discovery","detail","monitor","login"]
    started_at_epoch: float
    finished_at_epoch: Optional[float]=None
    status: str="started"
    reason: Optional[str]=None
    failure_kind: Optional[str]=None
    login_stage: Optional[str]=None
    failure_streak: Optional[int]=None
    retry_after_seconds: Optional[int]=None
    platform_retry_after_seconds: Optional[int]=None
    httpx_sends: Optional[int]=None
    httpx_charged: Optional[int]=None
    httpx_count_accuracy: Optional[Literal["exact","lower_bound","unknown"]]=None
    non_httpx_stack: list[str]=Field(default_factory=list)
    httpx_by_group: Optional[dict[str,int]]=None
    request_budget: int
    posts_observed: Optional[int]=None
    bili_send_gap_seconds: Optional[float]=None
    recent_platform_runs: int
    session_label: Optional[str]=None


class State(Record):
    attempts: dict[str,list[float]]=Field(default_factory=dict)
    cooldown: dict[str,float]=Field(default_factory=dict)
    failure_streaks: dict[str,int]=Field(default_factory=dict)
    paused: dict[str,str]=Field(default_factory=dict)
    latest: dict[str,dict]=Field(default_factory=dict)
    followups: dict[str,dict]=Field(default_factory=dict)
    history: list[RunLog]=Field(default_factory=list,max_length=200)

    def pace(self,platform,current,limits):
        recent=sum(0<=current-t<3600 for t in self.attempts.get(platform,[]))
        if platform!="bili":
            return recent,None
        # The baseline applies after a quiet hour. Increase the spacing as the
        # rolling cap approaches; never speed up beyond the configured floor.
        pressure=min(2,recent) if limits.adaptive_bili_pacing else 0
        return recent,min(5.0,limits.min_bili_httpx_interval_seconds+pressure)

    def record_outcome(self,platform,current,limits,result,*,manual_login=False):
        status=result["status"]
        kind=result.get("failure_kind")
        if status=="paused":
            self.paused[platform]=result["reason"]
        elif status=="login_required":
            self.paused[platform]="login_required"
        elif (status=="ok" or (status=="partial" and not result.get("reason")
                                and result.get("posts_observed",0)>0)):
            self.failure_streaks.pop(platform,None)
            self.cooldown.pop(platform,None)
            if manual_login and self.paused.get(platform)=="login_required":
                self.paused.pop(platform,None)
        elif kind in {"platform_rate_limit","login_unverified","unverified_empty","collector_error","timeout"}:
            streak=self.failure_streaks.get(platform,0)+1
            self.failure_streaks[platform]=streak
            base=limits.failure_cooldown_seconds
            if kind=="platform_rate_limit":
                base=max(base,PLATFORM_RATE_LIMIT_FLOOR)
            delay=max(min(base*(2**min(streak-1,8)),max(base,FAILURE_BACKOFF_CAP)),
                      result.get("platform_retry_after_seconds",0))
            self.cooldown[platform]=current+delay
            result.update(retry_after_seconds=delay,failure_streak=streak)

    def check(self,platform,current,limits,*,background=False,followup=False,manual_login=False):
        if platform in self.paused and not (manual_login and self.paused[platform]=="login_required"):
            if self.paused[platform]=="login_required":
                return {"status":"login_required","reason":"login_required","manual_login_required":True}
            return {"status":"paused","reason":self.paused[platform],"manual_resume_required":True}
        if self.cooldown.get(platform,0)>current:
            latest=self.latest.get(platform,{})
            return {"status":"cooldown","reason":latest.get("reason") or "previous_run_unverified_or_failed",
                    "retry_after_seconds":math.ceil(self.cooldown[platform]-current),
                    "retry_at_epoch":self.cooldown[platform],
                    **{k:latest[k] for k in ("failure_kind","next_action") if latest.get(k)},
                    **({"failure_streak":self.failure_streaks[platform]} if platform in self.failure_streaks else {})}
        self.attempts={p:sorted(t for t in times if current-t<86400) for p,times in self.attempts.items()}
        platform_times=self.attempts.get(platform,[])
        waits=[]
        if not followup and platform_times and current-platform_times[-1]<limits.min_platform_interval_seconds:
            waits.append((platform_times[-1]+limits.min_platform_interval_seconds,"platform_interval"))
        for capacity,window,reason,reserve in (
            (limits.max_platform_runs_per_hour,3600,"platform_hour",1),
            (limits.max_platform_runs_per_day,86400,"platform_day",4),
        ):
            recent=[t for t in platform_times if current-t<window]
            if background and capacity==1 and not limits.allow_background_on_single_slot:
                return {"status":"paused","reason":"single_slot_reserved_for_interactive",
                        "next_action":"use_interactive_collection_or_enable_background_on_single_slot"}
            if background and capacity>1:
                capacity=max(1,capacity-reserve)
                reason="reserved_for_interactive_"+reason
            if len(recent)>=capacity:
                waits.append((recent[-capacity]+window,reason))
        if waits:
            until,reason=max(waits)
            return {"status":"rate_limited","reason":reason,"retry_after_seconds":math.ceil(until-current)}
        return None


def state_file(checkout):
    return Path(checkout)/".media-watch-collector.guard.json"


def run_history(checkout,platform,limit):
    try:
        state=State.model_validate_json(state_file(checkout).read_bytes())
    except FileNotFoundError:
        return {"status":"ok","runs":[]}
    except (OSError,ValueError):
        return {"status":"guard_unavailable","runs":[]}
    runs=[run.model_dump() for run in reversed(state.history)
          if platform is None or run.platform==platform]
    return {"status":"ok","runs":runs[:limit],"scope":"most_recent_200_started_runs_across_platforms"}


def health(checkout,limits,current,platforms=()):
    try:
        state=State.model_validate_json(state_file(checkout).read_bytes())
    except FileNotFoundError:
        state=State()
    except (OSError,ValueError):
        return {"guard_status":"unavailable"}
    return {
        platform:{
            "runs_in_last_hour":sum(current-t<3600 for t in state.attempts.get(platform,[])),
            "runs_in_last_day":sum(current-t<86400 for t in state.attempts.get(platform,[])),
            "failure_streak":state.failure_streaks.get(platform,0),
            "next_run":state.check(platform,current,limits) or {"status":"eligible"},
            "next_background_run":state.check(platform,current,limits,background=True) or {"status":"eligible"},
            "latest":state.latest.get(platform),
        } for platform in sorted(state.attempts.keys()|state.latest.keys()|state.paused.keys()|set(platforms))
    }

def _legacy_lock(checkout):
    return Path(checkout)/".media-watch-collector.lock"


@contextmanager
def run_locks(checkout, platform):
    """Lease one browser profile and one of two cross-platform run slots."""
    root=Path(checkout)
    if platform not in {"bili","xhs","dy","ks","wb","tieba","zhihu"}:
        raise ValueError("unsupported platform lock")
    with ExitStack() as stack:
        legacy=stack.enter_context(_legacy_lock(checkout).open("a+"))
        try:
            fcntl.flock(legacy,fcntl.LOCK_SH|fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunBusy("older_collector_active") from None
        specific=stack.enter_context((root/f".media-watch-{platform}.run.lock").open("a+"))
        try:
            fcntl.flock(specific,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunBusy("platform_in_progress") from None
        for slot in range(CONCURRENT_PLATFORMS):
            available=stack.enter_context((root/f".media-watch-slot-{slot}.run.lock").open("a+"))
            try:
                fcntl.flock(available,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            yield (legacy.fileno(),specific.fileno(),available.fileno())
            return
        raise RunBusy("parallel_capacity")


@contextmanager
def locked_state(checkout):
    path=_legacy_lock(checkout)
    state_path=state_file(checkout)
    with path.open("a+") as legacy, (Path(checkout)/".media-watch-state.lock").open("a+") as lock:
        fcntl.flock(legacy,fcntl.LOCK_SH|fcntl.LOCK_NB)
        until=monotonic()+2
        while True:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if monotonic()>=until:
                    raise
                sleep(0.02)
        if state_path.exists():
            state=State.model_validate_json(state_path.read_bytes())
        else:
            # Preserve attempts made by previous releases before the upgrade.
            legacy.seek(0)
            previous=legacy.read().strip()
            state=State(attempts=json.loads(previous)) if previous else State()

        def save():
            tmp=None
            try:
                with NamedTemporaryFile(dir=state_path.parent,prefix=".media-guard-",delete=False) as stream:
                    tmp=Path(stream.name)
                    stream.write(state.model_dump_json().encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                tmp.replace(state_path)
            finally:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)

        yield state,save
