"""Cloud scene expansion, persistence, safe filling and single-image regression."""
import io,json,os,sys,tempfile,threading,time,unittest,zipfile
from pathlib import Path
from unittest.mock import patch
import httpx
from fastapi.testclient import TestClient
from PIL import Image

TEMP=tempfile.TemporaryDirectory();os.environ['STUDIO_DATA']=TEMP.name
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app,scene_details

BRIEF='  一个现代咖啡馆，整体明亮风格。\n保留木质细节。 '
WALLS={'north':'北面是一扇大窗，窗下白色矮柜。','east':'东面吧台位于北端，南端是入口。','south':'南面中段是一排软包座位。','west':'西面北端绿植，中段橡木书架，南端圆桌。'}

class SceneDetailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.SECRET.write_text(json.dumps([{'id':'gpt-cloud','kind':'image','model':'gpt-image-2','protocol':'openai-image','base_url':'https://cloud.test/v1','api_key':'PRIVATE_SCENE_SECRET','max_refs':16}]))
        cls.client=TestClient(app.app);cls.client.__enter__()
    @classmethod
    def tearDownClass(cls):cls.client.__exit__(None,None,None)
    def scene(self):
        item=self.client.post('/api/items',json={'kind':'scene','name':'场景测试'}).json()
        self.client.put('/api/items/'+item['id'],json={'provider':'gpt-cloud','prompt':'这是单张原文，AI 不可改动。','settings':{'multi_view':True,'scene_brief':BRIEF}})
        return item['id']
    def state(self):return self.client.get('/api/state').json()
    def item(self,iid):return next(i for i in self.state()['items'] if i['id']==iid)
    def wait(self,jid):
        for _ in range(100):
            job=next(j for j in self.state()['scene_details'] if j['id']==jid)
            if job['status'] not in ('queued','running'):return job
            time.sleep(.03)
        self.fail('scene timeout')
    def test_01_cloud_wire_and_fill_keep_image_prompt(self):
        iid=self.scene();seen=[];original=httpx.Client
        def handle(request):
            seen.append(json.loads(request.content))
            final={'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':json.dumps(WALLS,ensure_ascii=False)}]}]}
            text='data: '+json.dumps({'type':'response.completed','response':final})+'\n\ndata: [DONE]\n\n'
            return httpx.Response(200,text=text,headers={'content-type':'text/event-stream'})
        with patch.object(scene_details.httpx,'Client',side_effect=lambda **kw:original(transport=httpx.MockTransport(handle))):
            r=self.client.post('/api/items/'+iid+'/scene-details');self.assertEqual(r.status_code,200,r.text);job=self.wait(r.json()['id'])
        self.assertEqual(job['status'],'ready');self.assertEqual(seen[0]['input'],[{'role':'user','content':BRIEF}]);self.assertEqual(seen[0]['model'],'gpt-6.1-sol')
        self.assertNotIn('h3',seen[0]['instructions'].lower());self.assertNotIn('scene_walls',self.item(iid)['settings'])
        r=self.client.post('/api/scene-details/'+job['id']+'/apply',json={});self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.item(iid)['settings']['scene_walls'],WALLS);self.assertEqual(self.item(iid)['prompt'],'这是单张原文，AI 不可改动。')
        app.init_scene_details_db();self.assertEqual(next(j for j in self.state()['scene_details'] if j['id']==job['id'])['status'],'applied')
        with zipfile.ZipFile(io.BytesIO(self.client.get('/api/export/default').content)) as z:
            text=z.read('workspace.json').decode();self.assertIn('scene_details',json.loads(text));self.assertNotIn('PRIVATE_SCENE_SECRET',text)

    def test_02_edits_during_generation_require_explicit_adoption(self):
        iid=self.scene();started=threading.Event();finish=threading.Event()
        def slow(*args):started.set();finish.wait(5);return WALLS
        with patch.object(scene_details,'generate_scene_walls',side_effect=slow):
            jid=self.client.post('/api/items/'+iid+'/scene-details').json()['id'];self.assertTrue(started.wait(3))
            try:
                self.assertEqual(self.client.post('/api/items/'+iid+'/scene-details').status_code,409)
                self.assertEqual(self.client.delete('/api/items/'+iid).status_code,409)
                self.client.put('/api/items/'+iid,json={'prompt':'手动图片原文','settings':{'multi_view':True,'scene_brief':'改为夜间风格','scene_walls':{'north':'用户手动北墙'},'seed':123}})
            finally:finish.set()
            self.wait(jid)
        self.assertEqual(self.client.post('/api/scene-details/'+jid+'/apply',json={}).status_code,409)
        self.assertEqual(self.item(iid)['settings']['scene_walls'],{'north':'用户手动北墙'})
        self.assertEqual(self.client.post('/api/scene-details/'+jid+'/apply',json={'force':True}).status_code,200)
        item=self.item(iid);self.assertEqual(item['prompt'],'手动图片原文');self.assertEqual(item['settings']['scene_brief'],'改为夜间风格');self.assertEqual(item['settings']['seed'],123)
        self.client.put('/api/items/'+iid,json={'settings':{**item['settings'],'scene_walls':{'north':'采用后继续手动改'}}})
        self.assertEqual(self.client.post('/api/scene-details/'+jid+'/apply',json={}).status_code,200)
        self.assertEqual(self.item(iid)['settings']['scene_walls'],{'north':'采用后继续手动改'})

    def test_03_invalid_failure_does_not_replace_manual_walls(self):
        iid=self.scene();self.client.put('/api/items/'+iid,json={'settings':{'multi_view':True,'scene_brief':BRIEF,'scene_walls':WALLS}})
        original=httpx.Client
        def handle(request):return httpx.Response(200,json={'status':'completed','output_text':'{"north":"only one"}'})
        with patch.object(scene_details.httpx,'Client',side_effect=lambda **kw:original(transport=httpx.MockTransport(handle))):
            jid=self.client.post('/api/items/'+iid+'/scene-details').json()['id'];job=self.wait(jid)
        self.assertEqual(job['status'],'failed');self.assertEqual(self.item(iid)['settings']['scene_walls'],WALLS)
        with patch.object(scene_details,'generate_scene_walls',side_effect=ValueError('PRIVATE_SCENE_SECRET failed')):
            jid=self.client.post('/api/items/'+iid+'/scene-details').json()['id'];self.wait(jid)
        self.assertNotIn('PRIVATE_SCENE_SECRET',json.dumps(self.state()))

    def test_04_manual_walls_need_no_ai_or_picture_prompt_single_stays_verbatim(self):
        iid=self.scene();url='/api/items/'+iid
        self.client.put(url,json={'prompt':'','settings':{'multi_view':True,'scene_brief':BRIEF,'scene_walls':WALLS}})
        b=io.BytesIO();Image.new('RGB',(32,32),'blue').save(b,'PNG');seen=[]
        def image(p,prompt,refs,settings,report):seen.append(prompt);return [(b.getvalue(),'image/png')]
        with patch.object(app,'generate_image',side_effect=image):
            r=self.client.post(url+'/generate');self.assertEqual(r.status_code,200,r.text)
            for _ in range(100):
                job=next(j for j in self.state()['jobs'] if j['id']==r.json()['id'])
                if job['status'] not in ('queued','running'):break
                time.sleep(.02)
        self.assertEqual(job['status'],'completed');self.assertTrue(all(p.startswith(BRIEF) for p in seen));self.assertEqual(len(seen),2)
        raw='  直接出单张，保持换行。\n 原文  '
        self.client.put(url,json={'prompt':raw,'settings':{'multi_view':False,'scene_brief':BRIEF,'scene_walls':WALLS}});seen=[]
        with patch.object(app,'generate_image',side_effect=image):
            r=self.client.post(url+'/generate')
            for _ in range(100):
                job=next(j for j in self.state()['jobs'] if j['id']==r.json()['id'])
                if job['status'] not in ('queued','running'):break
                time.sleep(.02)
        self.assertEqual(seen,[raw]);self.assertEqual(self.item(iid)['prompt'],raw)

    def test_05_empty_brief_and_non_scene_are_rejected(self):
        iid=self.scene();self.client.put('/api/items/'+iid,json={'settings':{'multi_view':True}})
        self.assertEqual(self.client.post('/api/items/'+iid+'/scene-details').status_code,400)
        role=self.client.post('/api/items',json={'kind':'character','name':'角色'}).json()['id']
        self.assertEqual(self.client.post('/api/items/'+role+'/scene-details').status_code,400)

if __name__=='__main__':unittest.main(verbosity=2)
