import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from media_watch.agent_reach import import_result
from media_watch import relevance, research
from media_watch.collect import Config
from media_watch.store import Store


def envelope(channel, action, items):
    return {'schema_version':1,'ok':True,'channel':channel,'action':action,
            'backend':'opencli','items':items,'meta':{},'error':None}


class AgentReachImport(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'db.sqlite')
        self.url='https://www.xiaohongshu.com/explore/0123456789abcdef01234567?xsec_token=secret'

    def test_search_read_comments_are_indexed_with_clear_limitations(self):
        search=envelope('xiaohongshu','search',[{'url':self.url,'title':'租房经验','text':None,'author':'房东','raw':{}}])
        result=import_result(self.store,search)
        ref=result['candidates'][0]['item_ref']
        read=envelope('xiaohongshu','read',[{'url':self.url,'title':'租房经验','text':'房租每月 3000 元', 'author':'房东','raw':{}}])
        import_result(self.store,read,self.url)
        comments=envelope('xiaohongshu','comments',[{'text':'请问多少钱','author':'租客','raw':{'userId':'user1','time':'昨天','is_reply':True,'reply_to':'房东'}}])
        import_result(self.store,comments,self.url)
        post=self.store.item(ref,None)
        self.assertNotIn('secret',post['url'])
        self.assertEqual(self.store.page(ref,'body',None,10,None)['items'][0]['text'],'房租每月 3000 元')
        discussion=self.store.discussion(ref,None,10,None)
        comment=discussion['items'][0]
        self.assertEqual(comment['author_id'],'user1')
        self.assertIsNone(comment.get('parent_id'))
        self.assertEqual(comment['value']['identity'],'content_fingerprint_not_comment_id')
        self.assertIsNone(comment.get('published_at'))
        self.assertIn('not stable',discussion['coverage']['reason'])
        self.assertEqual(import_result(self.store,comments,self.url)['unchanged'],1)

    def test_reddit_read_splits_comments_from_post_text(self):
        url='https://www.reddit.com/r/example/comments/abc123/topic/'
        search=envelope('reddit','search',[{'url':url,'title':'Question','text':'post', 'raw':{'preview_image_url':'https://img.example/a.jpg?sig=x'}}])
        result=import_result(self.store,search)
        ref=result['candidates'][0]['item_ref']
        read=envelope('reddit','read',[{'url':url,'title':None,'text':'post plus merged comment','raw':{
            'post':{'type':'POST','text':'Question\n\npost','author':'poster'},
            'comments':[{'type':'L0','text':'A useful comment','author':'reader'},
                        {'type':'L1','text':'[+12 more replies]','author':''}]}}])
        import_result(self.store,read,url)
        self.assertNotIn('merged comment',self.store.page(ref,'body',None,10,None)['items'][0]['text'])
        comments=self.store.discussion(ref,None,10,None)['items']
        self.assertEqual([c['text'] for c in comments],['A useful comment'])
        from media_watch.media import manifest
        self.assertEqual(manifest(self.store,ref)['assets'][0]['url'],'https://img.example/a.jpg')

    def test_failure_and_untrusted_target_never_ingest(self):
        with self.assertRaises(ValueError): import_result(self.store,{'schema_version':1,'ok':False,'error':{'code':'RATE_LIMITED'}})
        with self.assertRaises(ValueError): import_result(self.store,envelope('xiaohongshu','read',[{'text':'bad'}]),'https://evil.example/explore/0123456789abcdef01234567')
        with self.assertRaises(ValueError): import_result(self.store,envelope('xiaohongshu','comments',[]),self.url)
        self.assertEqual(self.store.sources(),[])

    def test_mcp_result_import_and_invalid_result(self):
        async def run():
            root=Path(__file__).resolve().parents[1]
            args=StdioServerParameters(command=sys.executable,cwd=root,args=['-m','media_watch','--db',str(Path(self.tmp.name)/'mcp.sqlite'),'serve'])
            async with stdio_client(args) as (r,w), ClientSession(r,w) as client:
                await client.initialize()
                reply=await client.call_tool('import_agent_reach_result',{'envelope':envelope('xiaohongshu','search',[
                    {'url':self.url,'title':'租房经验','raw':{}}])})
                self.assertFalse(reply.isError)
                self.assertEqual(reply.structuredContent['posts_observed'],1)
                failed=await client.call_tool('import_agent_reach_result',{'envelope':{'schema_version':1,'ok':False}})
                self.assertEqual(failed.structuredContent['status'],'invalid_result')
                results=await client.call_tool('search',{'query':'租房','sections':['title']})
                self.assertEqual(results.structuredContent['items'][0]['source'],'agent-reach-xhs')
        anyio.run(run)

    def test_cli_import(self):
        file=Path(self.tmp.name)/'result.json'
        file.write_text(json.dumps(envelope('xiaohongshu','search',[{'url':self.url,'title':'租房','raw':{}}])))
        proc=subprocess.run([sys.executable,'-m','media_watch','--db',str(Path(self.tmp.name)/'cli.sqlite'),
                             'import-agent-reach',str(file)],capture_output=True,text=True)
        self.assertEqual(proc.returncode,0,proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['posts_observed'],1)

    def test_platform_research_indexes_imported_source_and_detects_same_post(self):
        result=import_result(self.store,envelope('xiaohongshu','search',[
            {'url':self.url,'title':'租房经验','text':'北京租房经验，自费入住体验','raw':{}}]))
        cfg=Config(checkout=self.tmp.name,python=sys.executable,live_search_platforms=['xhs'])
        plan=research.Plan(question='北京租房',platforms=['xhs'],max_details=0,max_discovery=1,
                           angles=[research.Angle(name='租房',queries=['北京租房'])])
        job=research.start(self.store,cfg,plan)['job_id']
        with self.store.connect() as db:
            row=db.execute('SELECT * FROM research_jobs WHERE id=?',(job,)).fetchone()
        research._seed(self.store,row,json.loads(row['plan']))
        self.assertEqual(research.status(self.store,job)['candidate_count'],1)
        a={'url':self.url}; b={'url':'https://www.xiaohongshu.com/search_result/0123456789abcdef01234567?different=1'}
        self.assertEqual(relevance.similarity_keys(a)[0],relevance.similarity_keys(b)[0])
        a={'url':'https://old.reddit.com/r/Python/comments/abc123/old_slug/'}
        b={'url':'https://www.reddit.com/r/python/comments/abc123/'}
        self.assertEqual(relevance.similarity_keys(a)[0],relevance.similarity_keys(b)[0])


if __name__=='__main__': unittest.main()
