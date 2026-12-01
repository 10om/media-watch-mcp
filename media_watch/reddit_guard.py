"""One durable request lane for the Reddit API and public feed."""
from . import platform_compat as fcntl
import time


def _legacy(db):
    db.execute('CREATE TABLE IF NOT EXISTS reddit_api_state(id INTEGER PRIMARY KEY CHECK(id=1), last_at REAL NOT NULL, paused INTEGER NOT NULL)')
    db.execute('INSERT OR IGNORE INTO reddit_api_state VALUES(1,0,0)')
    return db.execute('SELECT last_at,paused FROM reddit_api_state WHERE id=1').fetchone()


def status(store):
    now=time.time()
    with store.connect() as db:
        table=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reddit_api_state'").fetchone()
        legacy=db.execute('SELECT last_at,paused FROM reddit_api_state WHERE id=1').fetchone() if table else None
        row=db.execute("SELECT blocked_until,reason FROM research_source_guard WHERE platform='reddit'").fetchone()
    legacy=legacy or {'last_at':0,'paused':0}
    if legacy['paused'] or (row and row['reason'] in ('reddit_access_denied','reddit_api_refusal_manual_review','reddit_api_refusal_manual_resume_required')):
        return {'status':'paused','reason':'reddit_refusal_manual_review'}
    until=max(legacy['last_at']+180,row['blocked_until'] if row else 0)
    if until>now:
        return {'status':'cooldown','reason':row['reason'] if row and row['blocked_until']>=until else 'reddit_interval',
                'retry_after_seconds':max(1,int(until-now)+1),'next_at_epoch':until}
    return {'status':'ready'}


def run(store, action):
    with store.path.with_suffix(store.path.suffix+'.reddit.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status':'busy','reason':'reddit_in_progress','retry_after_seconds':10}
        state=status(store)
        if state['status']!='ready':
            return state
        now=time.time()
        with store.connect(write=True) as db:
            _legacy(db)
            db.execute('INSERT OR REPLACE INTO research_source_guard VALUES(?,?,?)',('reddit',now+180,'reddit_interval'))
            db.execute('UPDATE reddit_api_state SET last_at=? WHERE id=1',(now,))
        result=action()
        wait=315360000 if result['status']=='paused' else result.get('retry_after_seconds',900) if result['status'] not in ('ok',) else 180
        with store.connect(write=True) as db:
            db.execute('INSERT OR REPLACE INTO research_source_guard VALUES(?,?,?)',('reddit',time.time()+wait,
                       result.get('reason') or 'reddit_interval'))
            if result['status']=='paused':
                db.execute('UPDATE reddit_api_state SET paused=1 WHERE id=1')
        return result


def resume(store):
    with store.path.with_suffix(store.path.suffix+'.reddit.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status':'busy','reason':'reddit_in_progress'}
        with store.connect(write=True) as db:
            legacy=_legacy(db)
            row=db.execute("SELECT blocked_until,reason FROM research_source_guard WHERE platform='reddit'").fetchone()
            db.execute('UPDATE reddit_api_state SET paused=0 WHERE id=1')
            reasons=('reddit_access_denied','reddit_api_refusal_manual_review','reddit_api_refusal_manual_resume_required')
            if legacy['paused'] or (row and row['reason'] in reasons):
                until=max(time.time()+180,row['blocked_until'] if row and row['reason'] not in reasons else 0)
                db.execute('INSERT OR REPLACE INTO research_source_guard VALUES(?,?,?)',('reddit',until,'reddit_interval'))
        return {'status':'resumed','source':'reddit','note':'shared Reddit lane; normal interval still applies'}
