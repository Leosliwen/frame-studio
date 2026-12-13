import io,json,os,sys,tempfile,time,unittest,zipfile
from pathlib import Path
from unittest.mock import patch
import httpx
from fastapi.testclient import TestClient

temp=tempfile.TemporaryDirectory();os.environ['STUDIO_DATA']=temp.name
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app,assistant_service

PROMPT='  保留原文 <test> & 引号"。\n第二行  '

class ChatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.SECRET.write_text(json.dumps([{'id':'gpt-cloud','model':'gpt-image-2','kind':'image','base_url':'https://cloud.test/v1','api_key':'PRIVATE_TEST_KEY','max_refs':16}]))
        cls.calls=[];cls.mode='ok'
        cls.original=httpx.Client
        def handle(request):
            if request.url.path.endswith('/models'):return httpx.Response(200,json={'data':[{'id':m[0]} for m in assistant_service.MODELS]+[{'id':'gpt-image-2'}]})
            cls.calls.append(json.loads(request.content))
            if cls.mode=='error':return httpx.Response(429,json={'error':{'message':'limited PRIVATE_TEST_KEY'}})
            events=[{'type':'response.output_text.delta','delta':'你好'}, {'type':'response.output_text.delta','delta':'，世界。'}]
            if cls.mode!='cut':events.append({'type':'response.completed','response':{'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':'你好，世界。'}]}],'usage':{'input_tokens':10,'output_tokens':5}}})
            text=''.join('data: '+json.dumps(e,ensure_ascii=False)+'\n\n' for e in events)+'data: [DONE]\n\n'
            return httpx.Response(200,text=text,headers={'content-type':'text/event-stream'})
        cls.patch=patch.object(assistant_service.httpx,'Client',side_effect=lambda **kw:cls.original(transport=httpx.MockTransport(handle)))
        cls.client=TestClient(app.app);cls.client.__enter__();cls.patch.start()
    @classmethod
    def tearDownClass(cls):cls.patch.stop();cls.client.__exit__(None,None,None)
    def create(self,model='gpt-6.1-sol',effort='medium'):
        r=self.client.post('/api/chats',json={'workspace':'default','model':model,'effort':effort});self.assertEqual(r.status_code,200,r.text);return r.json()['id']
    def wait(self,cid):
        for _ in range(100):
            result=self.client.get('/api/chats/'+cid).json()
            if result['messages'][-1]['status'] not in ('queued','running'):return result
            time.sleep(.03)
        self.fail('timeout')
    def test_01_catalog_actual_models_and_model_specific_effort(self):
        r=self.client.get('/api/assistant/models');self.assertEqual(r.status_code,200,r.text)
        models=r.json()['models'];self.assertNotIn('gpt-image-2',[m['id'] for m in models])
        self.assertNotIn('none',next(m for m in models if m['id']=='gpt-6.1-sol')['efforts'])
        self.assertIn('none',next(m for m in models if m['id']=='gpt-6.1-terra')['efforts'])
        self.assertEqual(self.client.post('/api/chats',json={'model':'gpt-6.1-sol','effort':'none'}).status_code,400)
    def test_02_chat_exact_text_reasoning_and_multi_turn_model_switch(self):
        cid=self.create();r=self.client.post('/api/chats/'+cid+'/messages',json={'content':PROMPT,'model':'gpt-6.1-sol','effort':'high'});self.assertEqual(r.status_code,200,r.text)
        result=self.wait(cid);self.assertEqual(result['messages'][-1]['content'],'你好，世界。')
        self.assertEqual(self.calls[-1]['input'],[{'role':'user','content':PROMPT}]);self.assertEqual(self.calls[-1]['reasoning'],{'effort':'high'})
        self.client.post('/api/chats/'+cid+'/messages',json={'content':'继续','model':'gpt-6.1-terra','effort':'low'})
        result=self.wait(cid)
        self.assertEqual(self.calls[-1]['model'],'gpt-6.1-terra');self.assertEqual(self.calls[-1]['reasoning'],{'effort':'low'})
        self.assertEqual(self.calls[-1]['input'],[{'role':'user','content':PROMPT},{'role':'assistant','content':'你好，世界。'},{'role':'user','content':'继续'}])
        self.assertEqual(len(result['messages']),4)
        app.init_assistant_db();self.assertEqual(self.client.get('/api/chats/'+cid).json()['messages'][-1]['status'],'completed')
    def test_03_failed_reply_retry_no_duplicate_user_and_no_secret(self):
        cid=self.create();type(self).mode='error'
        try:self.client.post('/api/chats/'+cid+'/messages',json={'content':PROMPT});result=self.wait(cid)
        finally:type(self).mode='ok'
        self.assertEqual(result['messages'][-1]['status'],'failed');self.assertNotIn('PRIVATE_TEST_KEY',json.dumps(result))
        self.client.post('/api/chats/'+cid+'/messages',json={'retry':True});result=self.wait(cid)
        self.assertEqual(len(result['messages']),2);self.assertEqual(result['messages'][-1]['status'],'completed')
    def test_04_cut_stream_keeps_partial_and_marks_failure(self):
        cid=self.create();type(self).mode='cut'
        try:self.client.post('/api/chats/'+cid+'/messages',json={'content':PROMPT});result=self.wait(cid)
        finally:type(self).mode='ok'
        self.assertEqual(result['messages'][-1]['status'],'failed');self.assertEqual(result['messages'][-1]['content'],'你好，世界。')
    def test_05_non_reasoning_model_omits_reasoning_and_export_contains_chats(self):
        cid=self.create('gpt-4.1','none');self.client.post('/api/chats/'+cid+'/messages',json={'content':PROMPT});self.wait(cid)
        self.assertNotIn('reasoning',self.calls[-1])
        with zipfile.ZipFile(io.BytesIO(self.client.get('/api/export/default').content)) as z:
            text=z.read('workspace.json').decode();self.assertIn('chats',json.loads(text));self.assertNotIn('PRIVATE_TEST_KEY',text)

    def test_06_template_off_does_not_inject_or_mutate_text(self):
        cid=self.create();self.client.post('/api/chats/'+cid+'/messages',json={'content':PROMPT})
        result=self.wait(cid)
        self.assertNotIn('instructions',self.calls[-1]);self.assertEqual(self.calls[-1]['input'][0]['content'],PROMPT)
        self.assertFalse(result['messages'][-1]['h3_template']['enabled'])

    def test_07_template_enabled_uses_official_reference_format_and_snapshot(self):
        from h3_templates import REF_FIELDS,VERSION
        cid=self.create();settings={'enabled':True,'mode':'ref2va','duration':5,'references':'Picture 1 是角色，Picture 2 是场景。'}
        r=self.client.post('/api/chats/'+cid+'/messages',json={'content':PROMPT,'h3_template':settings});self.assertEqual(r.status_code,200,r.text)
        result=self.wait(cid);wire=self.calls[-1]
        self.assertEqual(wire['input'],[{'role':'user','content':PROMPT}])
        instructions=wire['instructions'];indices=[instructions.index(f+':') for f in REF_FIELDS];self.assertEqual(indices,sorted(indices))
        self.assertIn(settings['references'],instructions);self.assertIn('MiniMaxAI/MiniMax-H3',instructions)
        stored=result['messages'][-1]['h3_template'];self.assertEqual(stored['mode'],'ref2va');self.assertEqual(stored['version'],VERSION)
        self.client.put('/api/chats/'+cid,json={'h3_template':{'enabled':False}})
        result=self.client.get('/api/chats/'+cid).json();self.assertFalse(result['chat']['h3_template']['enabled']);self.assertTrue(result['messages'][-1]['h3_template']['enabled'])
        self.client.post('/api/chats/'+cid+'/messages',json={'content':'普通聊天'})
        self.wait(cid);self.assertNotIn('instructions',self.calls[-1])

    def test_08_keyframe_template_settings_persist_and_validate(self):
        from h3_templates import BASE_FIELDS
        cid=self.create();settings={'enabled':True,'mode':'fl2va','duration':8,'references':'Picture 1 = 开门前，Picture 2 = 开门后。'}
        r=self.client.put('/api/chats/'+cid,json={'h3_template':settings});self.assertEqual(r.status_code,200,r.text)
        app.init_assistant_db();r=self.client.get('/api/chats/'+cid).json();self.assertEqual(r['chat']['h3_template']['duration'],8)
        self.client.post('/api/chats/'+cid+'/messages',json={'content':'人物打开门，不要对白。'});self.wait(cid)
        wire=self.calls[-1]['instructions'];indices=[wire.index(f+':') for f in BASE_FIELDS];self.assertEqual(indices,sorted(indices));self.assertIn('FL2VA',wire)
        self.assertNotIn('subject_definitions:',wire)
        for invalid in ({'enabled':'false'},{'enabled':True,'mode':'bad'},{'duration':3},{'mode':[]}):
            self.assertEqual(self.client.put('/api/chats/'+cid,json={'h3_template':invalid}).status_code,400)

    def test_09_retry_retains_original_template_when_not_overridden(self):
        cid=self.create();type(self).mode='error'
        settings={'enabled':True,'mode':'t2va','duration':6}
        try:self.client.post('/api/chats/'+cid+'/messages',json={'content':PROMPT,'h3_template':settings});self.wait(cid)
        finally:type(self).mode='ok'
        self.client.put('/api/chats/'+cid,json={'h3_template':{'enabled':False}})
        self.client.post('/api/chats/'+cid+'/messages',json={'retry':True});result=self.wait(cid)
        self.assertEqual(len(result['messages']),2);self.assertTrue(result['messages'][-1]['h3_template']['enabled']);self.assertIn('instructions',self.calls[-1])

    def test_10_template_catalog_identifies_official_sources(self):
        result=self.client.get('/api/assistant/h3-template');self.assertEqual(result.status_code,200)
        d=result.json();self.assertEqual(len(d['sources']),2);self.assertEqual(len(d['reference_fields']),6)
        self.assertTrue(all(s['url'].startswith('https://huggingface.co/MiniMaxAI/MiniMax-H3/') for s in d['sources']))

    def test_11_historical_template_revision_is_not_rewritten_on_read(self):
        cid=self.create();self.client.post('/api/chats/'+cid+'/messages',json={'content':PROMPT});result=self.wait(cid)
        mid=result['messages'][-1]['id'];old={'enabled':True,'mode':'t2va','duration':5,'version':'older-template-revision'}
        app.change('UPDATE chat_messages SET h3_template=? WHERE id=?',(json.dumps(old),mid))
        result=self.client.get('/api/chats/'+cid).json();self.assertEqual(result['messages'][-1]['h3_template']['version'],'older-template-revision')

if __name__=='__main__':unittest.main(verbosity=2)
