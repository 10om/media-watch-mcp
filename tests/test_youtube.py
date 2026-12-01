import io
from media_watch import platform_compat as fcntl
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from media_watch.store import Store
from media_watch.youtube import search, comments, status


class Response(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self,*args): self.close()


class YouTubeTest(unittest.TestCase):
    def test_search_indexes_description_as_sample_and_persists_budget(self):
        doc={'items':[{'id':{'videoId':'abcde123456'},'snippet':{'title':'咖啡测评',
             'description':'咖啡风味','channelId':'UC123','publishedAt':'2026-01-01T00:00:00Z'}}],
             'nextPageToken':'unused'}
        with TemporaryDirectory() as root, patch.dict(os.environ,{'MEDIA_WATCH_YOUTUBE_API_KEY':'secret'}), \
             patch('media_watch.youtube.build_opener') as opener:
            opener.return_value.open.side_effect=lambda *a,**kw: Response(json.dumps(doc).encode())
            db=Path(root)/'db'
            result=search(Store(db),'咖啡')
            self.assertEqual(result['posts_observed'],1)
            self.assertTrue(result['has_more'])
            item=Store(db).item(result['candidates'][0]['item_ref'],None)
            self.assertEqual(item['coverage']['transcript']['state'],'unknown')
            self.assertEqual(item['coverage']['body']['state'],'sampled')
            self.assertEqual(search(Store(db),'咖啡')['local_searches_used'],2)

    def test_denial_pauses_without_retry_and_key_not_returned(self):
        with TemporaryDirectory() as root, patch.dict(os.environ,{'MEDIA_WATCH_YOUTUBE_API_KEY':'secret'}), \
             patch('media_watch.youtube.build_opener') as opener:
            opener.return_value.open.side_effect=HTTPError('url',429,'limited',{},None)
            store=Store(Path(root)/'db')
            first=search(store,'test')
            second=search(store,'test')
            self.assertEqual((first['status'],second['status']),('paused','paused'))
            self.assertEqual(opener.return_value.open.call_count,1)
            self.assertNotIn('secret',str(first))
            state=status(store)
            self.assertEqual(state['status'],'paused')
            self.assertFalse(state['search_available'])
            self.assertNotIn('secret',str(state))

    def test_page_cursor_is_validated_and_sent(self):
        with TemporaryDirectory() as root, patch.dict(os.environ,{'MEDIA_WATCH_YOUTUBE_API_KEY':'secret'}), \
             patch('media_watch.youtube.build_opener') as opener:
            opener.return_value.open.side_effect=lambda *a,**kw: Response(json.dumps({'items':[],'nextPageToken':'cursor_2'}).encode())
            store=Store(Path(root)/'db')
            self.assertEqual(search(store,'coffee',page_token='bad&key=x')['status'],'invalid_request')
            opener.assert_not_called()
            result=search(store,'coffee',page_token='cursor_1')
            self.assertEqual(result['next_page_token'],'cursor_2')
            self.assertIn('pageToken=cursor_1',opener.return_value.open.call_args.args[0].full_url)
            self.assertEqual(result['local_searches_used'],1)

    def test_comments_preserve_thread_ids_and_creator_identity(self):
        doc={'items':[{'id':{'videoId':'abcde123456'},'snippet':{'title':'Demo','description':'demo','channelId':'UC123'}}]}
        thread={'items':[{'snippet':{'topLevelComment':{'id':'top1','snippet':{'textDisplay':'Question?',
                'authorChannelId':{'value':'viewer'},'publishedAt':'2026-01-01T00:00:00Z'}}},
                'replies':{'comments':[{'id':'top1.reply','snippet':{'textDisplay':'My answer',
                   'authorChannelId':{'value':'UC123'}}}]}}], 'nextPageToken':'next'}
        with TemporaryDirectory() as root, patch.dict(os.environ,{'MEDIA_WATCH_YOUTUBE_API_KEY':'secret'}), \
             patch('media_watch.youtube.build_opener') as opener:
            opener.return_value.open.side_effect=[Response(json.dumps(doc).encode()),Response(json.dumps(thread).encode())]
            store=Store(Path(root)/'db')
            ref=search(store,'demo')['candidates'][0]['item_ref']
            result=comments(store,ref)
            self.assertEqual(result['comments_observed'],2)
            self.assertTrue(result['has_more'])
            page=store.page(ref,'comments',None,20,None)
            rows={r['id']:r for r in page['items']}
            self.assertEqual(rows['top1.reply']['parent_id'],'top1')
            self.assertTrue(rows['top1.reply']['is_creator'])
            self.assertFalse(rows['top1']['is_creator'])
            self.assertEqual(store.item(ref,None)['coverage']['comments']['state'],'sampled')
            self.assertNotIn('secret',str(result))

    def test_comment_refusal_pauses_search_too(self):
        doc={'items':[{'id':{'videoId':'abcde123456'},'snippet':{'title':'Demo','description':'demo'}}]}
        with TemporaryDirectory() as root, patch.dict(os.environ,{'MEDIA_WATCH_YOUTUBE_API_KEY':'secret'}), \
             patch('media_watch.youtube.build_opener') as opener:
            opener.return_value.open.side_effect=[Response(json.dumps(doc).encode()),HTTPError('url',403,'denied',{},None)]
            store=Store(Path(root)/'db')
            ref=search(store,'demo')['candidates'][0]['item_ref']
            self.assertEqual(comments(store,ref)['status'],'paused')
            self.assertEqual(search(store,'demo')['status'],'paused')
            self.assertEqual(opener.return_value.open.call_count,2)

    def test_search_and_comments_respect_shared_inflight_lock(self):
        with TemporaryDirectory() as root, patch.dict(os.environ,{'MEDIA_WATCH_YOUTUBE_API_KEY':'secret'}), \
             patch('media_watch.youtube.build_opener') as opener:
            store=Store(Path(root)/'db')
            with store.path.with_suffix(store.path.suffix+'.youtube.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                self.assertEqual(search(store,'demo')['status'],'busy')
                self.assertEqual(comments(store,'a'*64)['status'],'busy')
            opener.assert_not_called()
