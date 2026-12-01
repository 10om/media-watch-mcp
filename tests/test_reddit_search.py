import io
from media_watch import platform_compat as fcntl
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from media_watch.reddit_search import search
from media_watch.store import Store
from media_watch import reddit, research, reddit_guard


class RedditSearchTest(unittest.TestCase):
    def test_oauth_search_indexes_sample_and_enforces_interval(self):
        body={'data':{'after':'t3_abc123','children':[{'data':{'id':'abc123','permalink':'/r/Python/comments/abc123/example/',
              'title':'queue design','selftext':'real discussion','author':'demo','created_utc':1700000000}}]}}
        env={'MEDIA_WATCH_REDDIT_ACCESS_TOKEN':'private-token','MEDIA_WATCH_REDDIT_USER_AGENT':'test-agent'}
        with TemporaryDirectory() as root, patch.dict(os.environ,env), patch('media_watch.reddit_search.build_opener') as opener:
            opener.return_value.open.side_effect=lambda *a,**k: io.BytesIO(json.dumps(body).encode())
            store=Store(Path(root)/'db')
            result=search(store,'queue')
            self.assertEqual(result['posts_observed'],1)
            self.assertTrue(result['has_more'])
            self.assertNotIn('private-token',str(result))
            item=store.item(result['candidates'][0]['item_ref'],None)
            self.assertEqual(item['coverage']['comments']['state'],'unknown')
            self.assertEqual(search(store,'queue')['status'],'cooldown')
            self.assertEqual(opener.return_value.open.call_count,1)

    def test_denial_persists_across_restart(self):
        env={'MEDIA_WATCH_REDDIT_ACCESS_TOKEN':'private-token','MEDIA_WATCH_REDDIT_USER_AGENT':'test-agent'}
        with TemporaryDirectory() as root, patch.dict(os.environ,env), patch('media_watch.reddit_search.build_opener') as opener:
            opener.return_value.open.side_effect=HTTPError('url',403,'forbidden',{},None)
            db=Path(root)/'db'
            self.assertEqual(search(Store(db),'queue')['status'],'paused')
            self.assertEqual(search(Store(db),'queue')['status'],'paused')
            self.assertEqual(opener.return_value.open.call_count,1)

    def test_page_cursor_is_validated_before_reserving_request(self):
        env={'MEDIA_WATCH_REDDIT_ACCESS_TOKEN':'token','MEDIA_WATCH_REDDIT_USER_AGENT':'agent'}
        with TemporaryDirectory() as root, patch.dict(os.environ,env), patch('media_watch.reddit_search.build_opener') as opener:
            opener.return_value.open.side_effect=lambda *a,**kw: io.BytesIO(json.dumps({'data':{'after':'t3_xyz','children':[]}}).encode())
            store=Store(Path(root)/'db')
            self.assertEqual(search(store,'queue',page_token='bad')['status'],'invalid_request')
            result=search(store,'queue',page_token='t3_abc')
            self.assertEqual(result['next_page_token'],'t3_xyz')
            self.assertIn('after=t3_abc',opener.return_value.open.call_args.args[0].full_url)

    def test_refusal_and_cooldown_apply_to_both_channels(self):
        env={'MEDIA_WATCH_REDDIT_ACCESS_TOKEN':'token','MEDIA_WATCH_REDDIT_USER_AGENT':'agent'}
        with TemporaryDirectory() as root, patch.dict(os.environ,env), \
             patch('media_watch.reddit_search.build_opener') as opener, \
             patch.object(reddit,'fetch',return_value={'status':'paused','reason':'reddit_access_denied'}) as feed:
            store=Store(Path(root)/'db')
            self.assertEqual(research.reddit_sample(store,'python')['status'],'paused')
            self.assertEqual(search(store,'queue')['status'],'paused')
            opener.assert_not_called()
            self.assertEqual(reddit_guard.resume(store)['status'],'resumed')
            self.assertEqual(search(store,'queue')['status'],'cooldown')
            self.assertEqual(feed.call_count,1)

    def test_api_refusal_blocks_feed_and_legacy_pause_survives(self):
        env={'MEDIA_WATCH_REDDIT_ACCESS_TOKEN':'token','MEDIA_WATCH_REDDIT_USER_AGENT':'agent'}
        with TemporaryDirectory() as root, patch.dict(os.environ,env), \
             patch('media_watch.reddit_search.build_opener') as opener, patch.object(reddit,'fetch') as feed:
            store=Store(Path(root)/'db')
            opener.return_value.open.side_effect=HTTPError('url',429,'limited',{},None)
            self.assertEqual(search(store,'queue')['status'],'paused')
            self.assertEqual(research.reddit_sample(store,'python')['status'],'paused')
            feed.assert_not_called()
            with store.connect(write=True) as db:
                db.execute('DELETE FROM research_source_guard')
            self.assertEqual(research.reddit_sample(store,'python')['status'],'paused')
            feed.assert_not_called()

    def test_inflight_lock_and_feed_rate_limit_block_api(self):
        env={'MEDIA_WATCH_REDDIT_ACCESS_TOKEN':'token','MEDIA_WATCH_REDDIT_USER_AGENT':'agent'}
        with TemporaryDirectory() as root, patch.dict(os.environ,env), \
             patch('media_watch.reddit_search.build_opener') as opener, \
             patch.object(reddit,'fetch',return_value={'status':'rate_limited','reason':'reddit_http_429','retry_after_seconds':900}):
            store=Store(Path(root)/'db')
            with store.path.with_suffix(store.path.suffix+'.reddit.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                self.assertEqual(search(store,'queue')['status'],'busy')
            self.assertEqual(research.reddit_sample(store,'python')['status'],'rate_limited')
            self.assertEqual(search(store,'queue')['status'],'cooldown')
            opener.assert_not_called()

    def test_feed_http_error_is_reported_without_response_body(self):
        with TemporaryDirectory() as root, patch.object(reddit,'https_get',
                side_effect=HTTPError('https://www.reddit.com',502,'private error',{},None)):
            store=Store(Path(root)/'db')
            result=research.reddit_sample(store,'python')
            self.assertEqual((result['status'],result['http_status']),('failed',502))
            self.assertNotIn('private error',str(result))
            self.assertEqual(research.reddit_status(store)['status'],'cooldown')
