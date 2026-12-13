"""Behavior checks using isolated storage and fake model responses (no API fees)."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

import httpx
from fastapi.testclient import TestClient
from PIL import Image,ImageDraw

TEMP=tempfile.TemporaryDirectory()
os.environ['STUDIO_DATA']=TEMP.name
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
import providers

PROMPT='  原始提示词 <Picture 1>，保留符号 & "引号"。\n第二行  \n'
def png(color):
    stream=io.BytesIO();Image.new('RGB',(64,64),color).save(stream,'PNG');return stream.getvalue()

class StudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.SECRET.write_text(json.dumps([
            {'id':'fake-image','name':'test','kind':'image','model':'test-image','protocol':'openai-image','base_url':'https://example.test/v1','api_key':'NEVER_EXPORT_THIS_SECRET','max_refs':4,'location':'cloud'},
            {'id':'h3-local','name':'H3','kind':'video','model':'test-video','protocol':'comfy-h3','max_refs':9,'location':'local'},
        ]))
        cls.client=TestClient(app.app);cls.client.__enter__()
        fixture=Path(TEMP.name)/'fixture';fixture.mkdir()
        for i,color in enumerate(('red','blue')):(fixture/f'frame{i:02d}.png').write_bytes(png(color))
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-framerate','1','-i',str(fixture/'frame%02d.png'),'-c:v','mpeg4','-y',str(fixture/'fixture.mp4')],check=True)
        cls.video=(fixture/'fixture.mp4').read_bytes()

    @classmethod
    def tearDownClass(cls):cls.client.__exit__(None,None,None)

    def getstate(self,w='default'):return self.client.get('/api/state',params={'workspace':w}).json()
    def item(self,kind='character',w='default'):
        r=self.client.post('/api/items',json={'workspace':w,'kind':kind,'name':'测试'+kind});self.assertEqual(r.status_code,200,r.text);return r.json()
    def upload(self,color,w='default'):
        r=self.client.post('/api/upload',params={'workspace':w},files={'file':('test.png',png(color),'image/png')});self.assertEqual(r.status_code,200,r.text);return r.json()
    def waitjob(self,jid):
        for _ in range(120):
            j=next(j for j in self.getstate()['jobs'] if j['id']==jid)
            if j['status'] not in ('queued','running'):return j
            time.sleep(.05)
        self.fail('worker timeout')

    def test_12_character_views_freeze_front_and_retry(self):
        item=self.item();ref=self.upload('green')['id'];seen=[]
        self.client.put('/api/items/'+item['id'],json={'prompt':PROMPT,'provider':'fake-image','refs':[ref],'settings':{'multi_view':True,'seed':0}})
        def generate(p,prompt,refs,settings,report):
            seen.append((prompt,[r['id'] for r in refs]));return [(png('orange'),'image/png')]
        with patch.object(app,'generate_image',side_effect=generate):
            job=self.waitjob(self.client.post('/api/items/'+item['id']+'/generate').json()['id'])
            self.assertEqual(job['status'],'completed',job['message'])
            self.assertEqual(len(job['outputs']),3)
            front,side,back=job['outputs']
            self.assertEqual(seen[0][1],[ref]);self.assertEqual(seen[1][1],[front,ref]);self.assertEqual(seen[2][1],[front,ref])
            self.assertTrue(all(x[0].startswith(PROMPT) for x in seen))
            retry=self.waitjob(self.client.post('/api/items/'+item['id']+'/generate',json={'view':'side','baseline':front}).json()['id'])
        self.assertEqual(len(retry['outputs']),1);self.assertEqual(seen[-1][1],[front,ref])
        results={m['id']:m for m in self.getstate()['media']}
        self.assertEqual(results[back]['metadata']['baseline'],front)
        self.assertEqual(results[side]['metadata']['view'],'side')
        self.assertEqual(job['snapshot']['prompt'],PROMPT)
        other=self.item()
        self.client.put('/api/items/'+other['id'],json={'prompt':'a','provider':'fake-image'})
        self.assertEqual(self.client.post('/api/items/'+other['id']+'/generate',json={'view':'side','baseline':front}).status_code,404)

    def test_13_scene_walls_directions_and_reference_budget(self):
        item=self.item('scene');url='/api/items/'+item['id'];walls={'north':'北墙蓝窗','east':'东墙红门，靠北','south':'南墙白柜','west':'西墙书架'}
        self.client.put(url,json={'prompt':PROMPT,'provider':'fake-image'})
        self.assertEqual(self.client.post(url+'/generate').status_code,400)
        self.client.put(url,json={'settings':{'multi_view':True,'scene_walls':walls}})
        plan=self.client.post(url+'/view-plan').json()['workflow']
        self.assertEqual(len(plan['steps']),2)
        for index,step in enumerate(plan['steps']):
            for key in (('north','east','west') if index==0 else ('south','east','west')):self.assertIn(walls[key],step['prompt'])
            self.assertNotIn(walls['south' if index==0 else 'north'],step['prompt'])
        self.assertIn('西面在画面左侧',plan['steps'][0]['prompt']);self.assertIn('东面在画面左侧',plan['steps'][1]['prompt'])
        refs=[self.upload('green')['id'] for _ in range(4)]
        self.client.put(url,json={'refs':refs})
        self.assertEqual(self.client.post(url+'/generate').status_code,400)
        # Generating only the baseline uses the full user reference budget.
        self.assertEqual(self.client.post(url+'/view-plan',json={'view':'south_north'}).status_code,200)
        self.client.put(url,json={'refs':[]})
        calls=[]
        def generate(p,prompt,refs,settings,report):calls.append([r['id'] for r in refs]);return [(png('blue'),'image/png')]
        with patch.object(app,'generate_image',side_effect=generate):job=self.waitjob(self.client.post(url+'/generate').json()['id'])
        self.assertEqual(job['status'],'completed',job['message']);self.assertEqual(calls,[[],[job['outputs'][0]]])

    def test_14_partial_views_survive_and_media_deletion_cleans_refs(self):
        item=self.item();url='/api/items/'+item['id']
        self.client.put(url,json={'prompt':PROMPT,'provider':'fake-image'})
        with patch.object(app,'generate_image',side_effect=[[(png('orange'),'image/png')],ValueError('side failed')]):
            job=self.waitjob(self.client.post(url+'/generate').json()['id'])
        self.assertEqual(job['status'],'failed');self.assertEqual(len(job['outputs']),1)
        mid=job['outputs'][0];m=next(m for m in self.getstate()['media'] if m['id']==mid);path=app.MEDIA/m['path']
        consumer=self.item('shot')
        self.client.put('/api/items/'+consumer['id'],json={'refs':[mid]})
        self.client.put(url,json={'settings':{'multi_view':True,'baseline_id':mid}})
        self.assertEqual(self.client.delete('/api/media/'+mid).status_code,200)
        self.assertFalse(path.exists());self.assertEqual(self.client.get('/media/'+mid).status_code,404)
        items={i['id']:i for i in self.getstate()['items']}
        self.assertEqual(items[consumer['id']]['refs'],[]);self.assertIsNone(items[item['id']]['selected'])
        self.assertNotIn('baseline_id',items[item['id']]['settings'])
        self.assertEqual(next(j for j in self.getstate()['jobs'] if j['id']==job['id'])['snapshot']['prompt'],PROMPT)

    def test_15_cannot_delete_running_reference(self):
        import threading
        ref=self.upload('green')['id'];item=self.item();started=threading.Event();finish=threading.Event()
        self.client.put('/api/items/'+item['id'],json={'prompt':'test','provider':'fake-image','refs':[ref],'settings':{}})
        def slow(*args):started.set();finish.wait(5);return [(png('orange'),'image/png')]
        with patch.object(app,'generate_image',side_effect=slow):
            jid=self.client.post('/api/items/'+item['id']+'/generate').json()['id'];self.assertTrue(started.wait(3))
            try:self.assertEqual(self.client.delete('/api/media/'+ref).status_code,409)
            finally:finish.set()
            self.waitjob(jid)
        self.assertEqual(self.client.delete('/api/media/'+ref).status_code,200)

    def test_16_multi_figure_front_is_saved_but_never_propagated(self):
        image=Image.new('RGB',(512,512),'white');draw=ImageDraw.Draw(image)
        for x in (65,220,375):
            draw.ellipse((x,25,x+55,85),fill='#332222');draw.rectangle((x-15,90,x+70,465),fill='#b4a692')
        out=io.BytesIO();image.save(out,'PNG');bad=out.getvalue()
        self.assertIsNotNone(app.character_layout_problem(bad));self.assertIsNone(app.character_layout_problem(png('orange')))
        item=self.item();url='/api/items/'+item['id']
        self.client.put(url,json={'prompt':PROMPT,'provider':'fake-image','settings':{'multi_view':True}})
        with patch.object(app,'generate_image',return_value=[(bad,'image/png')]) as generate:
            job=self.waitjob(self.client.post(url+'/generate').json()['id'])
        self.assertEqual(generate.call_count,1);self.assertEqual(job['status'],'failed');self.assertEqual(len(job['outputs']),1)
        mid=job['outputs'][0];result=next(m for m in self.getstate()['media'] if m['id']==mid)
        self.assertFalse(result['metadata']['baseline_usable'])
        self.assertIsNone(next(i for i in self.getstate()['items'] if i['id']==item['id'])['selected'])
        self.assertEqual(self.client.post(url+'/generate',json={'view':'side','baseline':mid}).status_code,400)
        self.assertEqual(job['snapshot']['prompt'],PROMPT);self.assertEqual(job['snapshot']['settings']['ratio'],'3:4')
        for step in job['snapshot']['workflow']['steps']:
            self.assertTrue(step['prompt'].startswith(PROMPT));self.assertNotIn('三视图',step['prompt']);self.assertNotIn('多视角',step['prompt'])

    def test_01_prompt_references_image_generation_and_history(self):
        item=self.item();refs=[self.upload('red')['id'],self.upload('green')['id']]
        body={'prompt':PROMPT,'provider':'fake-image','refs':refs,'settings':{'seed':0,'ratio':'1:1'}}
        r=self.client.put('/api/items/'+item['id'],json=body);self.assertEqual(r.status_code,200,r.text)
        seen=[]
        def fake_image(p,prompt,references,settings,report):
            seen.append((prompt,[r['id'] for r in references],settings));return [(png('orange'),'image/png')]
        with patch.object(app,'generate_image',side_effect=fake_image):
            job=self.client.post('/api/items/'+item['id']+'/generate');self.assertEqual(job.status_code,200,job.text)
            job=self.waitjob(job.json()['id'])
        self.assertEqual(job['status'],'completed',job['message'])
        self.assertEqual(seen,[(PROMPT,refs,body['settings'])])
        self.assertEqual(job['snapshot']['prompt'],PROMPT)
        self.assertEqual(job['snapshot']['prompt_sha256'],hashlib.sha256(PROMPT.encode()).hexdigest())
        self.assertEqual(job['snapshot']['refs'],refs)
        self.assertEqual(len(job['outputs']),1)
        selected=next(i for i in self.getstate()['items'] if i['id']==item['id'])['selected']
        self.assertEqual(selected,job['outputs'][0])
        # Deleting a library item preserves immutable media used by later shots.
        self.assertEqual(self.client.delete('/api/items/'+item['id']).status_code,200)
        self.assertEqual(self.client.get('/media/'+selected).status_code,200)

    def test_02_video_auto_tail_is_last_frame_and_reusable(self):
        item=self.item('shot')
        self.client.put('/api/items/'+item['id'],json={'prompt':PROMPT,'provider':'h3-local','settings':{'duration':4,'mode':'text'}})
        with patch.object(app,'generate_video',return_value=self.video):
            result=self.client.post('/api/items/'+item['id']+'/generate');self.assertEqual(result.status_code,200,result.text)
            job=self.waitjob(result.json()['id'])
        self.assertEqual(job['status'],'completed',job['message'])
        self.assertEqual(len(job['outputs']),2)
        tail=next(m for m in self.getstate()['media'] if m['id']==job['outputs'][1])
        self.assertEqual(tail['kind'],'tail')
        color=Image.open(io.BytesIO(self.client.get(tail['url']).content)).getpixel((32,32))
        self.assertGreater(color[2],200);self.assertLess(color[0],30)
        continuation=self.item('shot')
        r=self.client.put('/api/items/'+continuation['id'],json={'refs':[tail['id']],'settings':{'mode':'first'}})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()['refs'],[tail['id']])

    def test_03_credentials_not_returned_or_exported_and_origin_protected(self):
        self.assertNotIn('NEVER_EXPORT_THIS_SECRET',self.client.get('/api/state').text)
        exported=self.client.get('/api/export/default')
        with zipfile.ZipFile(io.BytesIO(exported.content)) as z:
            self.assertNotIn('NEVER_EXPORT_THIS_SECRET',z.read('workspace.json').decode())
            self.assertIn('workspace.json',z.namelist())
            self.assertTrue(any(p.startswith('media/') for p in z.namelist()))
        r=self.client.post('/api/workspaces',json={'name':'cross origin'},headers={'Origin':'https://evil.test'})
        self.assertEqual(r.status_code,403)

    def test_04_cross_workspace_refs_invalid_upload_and_reference_limits(self):
        wid=self.client.post('/api/workspaces',json={'name':'isolated'}).json()['id']
        ref=self.upload('red',wid)['id'];item=self.item()
        self.assertEqual(self.client.put('/api/items/'+item['id'],json={'refs':[ref]}).status_code,404)
        self.assertEqual(self.client.post('/api/upload',files={'file':('evil.svg',b'<svg/>','image/svg+xml')}).status_code,400)
        with self.assertRaises(ValueError):providers.validate_generation({'kind':'video','protocol':'comfy-h3','max_refs':9},[{},{}],{'mode':'reference','resolution':'768p','duration':4})

    def test_05_comfy_multi_image_graph_preserves_prompt_order_and_first_last(self):
        refs=[{'name':'角色','comfy_name':'one.png'},{'name':'场景','comfy_name':'two.png'}]
        g=providers.build_comfy_workflow(PROMPT,refs,{'mode':'reference','resolution':'544p','duration':4,'seed':0},'test')
        self.assertEqual(g['4']['inputs']['prompt'],PROMPT)
        self.assertEqual(g['4']['inputs']['task'],'多参考生成')
        self.assertEqual(g['101']['inputs']['image'],['100',0]);self.assertEqual(g['103']['inputs']['references'],['101',0])
        self.assertEqual(g['4']['inputs']['references'],['103',0]);self.assertEqual(g['4']['inputs']['seed'],0)
        fl=providers.build_comfy_workflow(PROMPT,refs,{'mode':'first_last'},'test')
        self.assertEqual(fl['4']['inputs']['first_image'],['100',0]);self.assertEqual(fl['4']['inputs']['last_image'],['102',0])

    def test_06_cloud_image_wire_prompt_exact_multi_ref(self):
        seen=[]
        def handle(request):
            seen.append(request)
            return httpx.Response(200,json={'data':[{'b64_json':base64.b64encode(png('yellow')).decode()}]})
        fake=httpx.Client(transport=httpx.MockTransport(handle))
        path=Path(TEMP.name)/'ref.png';path.write_bytes(png('green'))
        refs=[{'file':str(path),'mime':'image/png'}]*2
        p={'kind':'image','protocol':'openai-image','max_refs':16,'model':'gpt-image-2','base_url':'https://example.test/v1','api_key':'private'}
        with patch.object(providers,'client',return_value=fake):out=providers.generate_image(p,PROMPT,refs,{},lambda _:None)
        wire=json.loads(seen[0].content)
        self.assertEqual(wire['prompt'],PROMPT);self.assertEqual(len(wire['images']),2)
        self.assertEqual(str(seen[0].url),'https://example.test/v1/images/edits');self.assertEqual(len(out),1)

    def test_07_cloud_video_protocol_and_completed_url_saved(self):
        seen=[]
        def handle(request):
            seen.append(request)
            if request.url.host=='cdn.test':
                self.assertNotIn('authorization',request.headers)
                return httpx.Response(200,content=self.video,headers={'content-type':'video/mp4'})
            return httpx.Response(200,json={'status':'completed','video_url':'https://cdn.test/video.mp4'})
        p={'kind':'video','protocol':'json-video','model':'test','base_url':'https://example.test/v1','api_key':'private','max_refs':2}
        fake=httpx.Client(transport=httpx.MockTransport(handle))
        path=Path(TEMP.name)/'ref.png';path.write_bytes(png('green'))
        refs=[{'file':str(path),'mime':'image/png'}]*2
        with patch.object(providers,'client',return_value=fake):data=providers.generate_video(p,PROMPT,refs,{'duration':4},lambda _:None,lambda _:None,'id')
        self.assertEqual(data,self.video);wire=json.loads(seen[0].content)
        self.assertEqual(wire['prompt'],PROMPT);self.assertEqual(len(wire['images']),2)

    def test_08_queued_cancel_is_not_run(self):
        # Insert a queued record without placing it in the worker's queue.
        jid=app.uid();app.change('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?)',(jid,'default','none','image','queued','queued','{}','[]',None,time.time(),time.time()))
        self.assertEqual(self.client.post('/api/jobs/'+jid+'/cancel').status_code,200)
        with patch.object(app,'generate_image') as generate:
            app.run_job(jid);generate.assert_not_called()

    def test_09_cloud_widescreen_has_minimum_pixel_budget(self):
        seen=[]
        def handle(request):
            seen.append(json.loads(request.content));return httpx.Response(200,json={'data':[{'b64_json':base64.b64encode(png('yellow')).decode()}]})
        p={'kind':'image','protocol':'openai-image','max_refs':16,'model':'gpt-image-2','base_url':'https://example.test/v1'}
        with patch.object(providers,'client',return_value=httpx.Client(transport=httpx.MockTransport(handle))):providers.generate_image(p,PROMPT,[],{'ratio':'16:9','seed':0},lambda _:None)
        w,h=map(int,seen[0]['size'].split('x'))
        self.assertGreaterEqual(w*h,1024*1024);self.assertEqual(seen[0]['prompt'],PROMPT)
        self.assertNotIn('seed',seen[0])

    def test_10_local_image_multipart_keeps_all_references_and_prompt(self):
        seen=[]
        def handle(request):
            seen.append(request);return httpx.Response(200,json={'data':[{'b64_json':base64.b64encode(png('yellow')).decode()}]})
        path=Path(TEMP.name)/'local-ref.png';path.write_bytes(png('green'))
        refs=[{'file':str(path),'mime':'image/png'}]*2
        p={'kind':'image','protocol':'qwen-local','max_refs':4,'model':'qwen-image-2.1-turbo'}
        from contextlib import nullcontext
        with patch.object(providers,'qwen_session',return_value=nullcontext()),patch.object(providers,'client',return_value=httpx.Client(transport=httpx.MockTransport(handle))):providers.generate_image(p,PROMPT,refs,{'seed':0},lambda _:None)
        body=seen[0].content
        self.assertEqual(body.count(b'name="image"; filename='),2)
        self.assertIn(PROMPT.encode(),body)
        self.assertIn(b'name="seed"\r\n\r\n0',body)

    def test_11_cloud_text_video_uses_multipart_even_without_images(self):
        seen=[]
        def handle(request):
            seen.append(request);return httpx.Response(200,content=self.video,headers={'content-type':'video/mp4'})
        p={'kind':'video','protocol':'openai-video','model':'test','base_url':'https://example.test/v1','max_refs':1}
        with patch.object(providers,'client',return_value=httpx.Client(transport=httpx.MockTransport(handle))):data=providers.generate_video(p,PROMPT,[],{'duration':4},lambda _:None,lambda _:None,'id')
        self.assertEqual(data,self.video)
        self.assertTrue(seen[0].headers['content-type'].startswith('multipart/form-data'))
        self.assertIn(PROMPT.encode(),seen[0].content)

if __name__=='__main__':unittest.main(verbosity=2)
