"""Persistent, user-directed GPT chat over the existing private cloud connection."""
import json
import threading
import time
import httpx
from fastapi import HTTPException
from h3_templates import normalize_template,stored_template,build_h3_instructions,template_catalog

EFFORTS=['low','medium','high','xhigh','max']
MODELS=[
    ('gpt-6.1-sol','GPT-6.1 Sol','日常聊天、写作和复杂任务的默认选择',EFFORTS),
    ('gpt-6.1-terra','GPT-6.1 Terra','文字写作与修改',['none']+EFFORTS),
    ('gpt-6-astra','GPT-6 Astra','复杂分析和难题',EFFORTS),
    ('gpt-6-sol','GPT-6 Sol','通用对话与工作任务',['none']+EFFORTS),
    ('gpt-6-luna','GPT-6 Luna','简短、集中的日常任务',['none']+EFFORTS),
    ('gpt-4.1','GPT-4.1','通用对话，不提供思考强度调整',[]),
    ('gpt-4.1-mini','GPT-4.1 mini','轻量日常对话，不提供思考强度调整',[]),
]

def response_text(result):
    parts=[]
    for item in result.get('output',[]):
        if item.get('type')!='message':continue
        for block in item.get('content',[]):
            if block.get('type') in ('output_text','refusal'):
                parts.append(block.get('text',block.get('refusal','')))
    return ''.join(parts) or result.get('output_text','') or ''

def response_events(response):
    data=[]
    for line in response.iter_lines():
        if line.startswith('data:'):data.append(line[5:].lstrip())
        elif not line and data:
            value='\n'.join(data);data=[]
            if value=='[DONE]':continue
            yield json.loads(value)
    if data and '\n'.join(data)!='[DONE]':yield json.loads('\n'.join(data))

def install_assistant(app,connect,config,uid,now,one,rows,change):
    catalog_lock=threading.Lock();catalog_cache={};slots=threading.BoundedSemaphore(2)

    def initialize():
        with connect() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY,workspace TEXT,title TEXT,model TEXT,effort TEXT,created REAL,updated REAL);
            CREATE TABLE IF NOT EXISTS chat_messages(id TEXT PRIMARY KEY,chat TEXT,seq INTEGER,role TEXT,content TEXT,model TEXT,effort TEXT,status TEXT,error TEXT,usage TEXT,created REAL,updated REAL,UNIQUE(chat,seq));
            CREATE INDEX IF NOT EXISTS chats_workspace ON chats(workspace);
            CREATE INDEX IF NOT EXISTS chat_messages_chat ON chat_messages(chat,seq);
            ''')
            for table in ('chats','chat_messages'):
                if 'h3_template' not in {r['name'] for r in db.execute('PRAGMA table_info('+table+')')}:
                    db.execute("ALTER TABLE "+table+" ADD COLUMN h3_template TEXT NOT NULL DEFAULT '{}'")
            db.execute("UPDATE chat_messages SET status='interrupted',error='服务曾重启，已保存的内容仍在。可手动重试，不会自动重复发送。',updated=? WHERE status IN ('queued','running')",(now(),))

    def template_settings(value):
        try:return normalize_template(value)
        except ValueError as exc:raise HTTPException(400,str(exc)) from None

    def chat_public(chat):
        return {**chat,'h3_template':stored_template(json.loads(chat.get('h3_template') or '{}'))}

    def cloud():
        p=next((p for p in config() if p['id']=='gpt-cloud'),None)
        if not p or not p.get('api_key'):raise HTTPException(400,'现有云端连接未配置密钥')
        return p

    def catalog(refresh=False):
        p=cloud()
        with catalog_lock:
            if not refresh and catalog_cache.get('expires',0)>time.monotonic():return catalog_cache['models']
            try:
                with httpx.Client(timeout=20,trust_env=False) as h:
                    r=h.get(p['base_url'].rstrip('/')+'/models',headers={'Authorization':'Bearer '+p['api_key']})
                    if not r.is_success:raise ValueError()
                    names={m['id'] for m in r.json().get('data',[])}
            except Exception:
                if catalog_cache.get('models'):return catalog_cache['models']
                raise HTTPException(502,'暂时无法获取云端模型，请稍后刷新模型列表') from None
            models=[{'id':mid,'name':name,'description':desc,'efforts':efforts,'default_effort':'medium' if efforts else 'none'} for mid,name,desc,efforts in MODELS if mid in names]
            if not models:raise HTTPException(502,'此云端连接未返回可用的GPT聊天模型')
            catalog_cache.update(models=models,expires=time.monotonic()+300)
            return models

    def selection(model,effort):
        info=next((m for m in catalog() if m['id']==model),None)
        if not info:raise HTTPException(400,'该模型不在当前云端可用列表中，请刷新模型列表')
        if effort not in (info['efforts'] or ['none']):raise HTTPException(400,'所选模型不支持这个思考强度，请重新选择')
        return info

    def messages(cid):
        out=rows('SELECT * FROM chat_messages WHERE chat=? ORDER BY seq',(cid,))
        for m in out:
            m['usage']=json.loads(m['usage']) if m['usage'] else None
            m['h3_template']=stored_template(json.loads(m.get('h3_template') or '{}'))
        return out

    def run_message(mid,history):
        m=one('SELECT * FROM chat_messages WHERE id=?',(mid,));text='';p=None
        try:
            with slots:
                change("UPDATE chat_messages SET status='running',updated=? WHERE id=?",(now(),mid))
                p=cloud()
                payload={'model':m['model'],'input':history,'stream':True,'store':False,'max_output_tokens':32768}
                instructions=build_h3_instructions(json.loads(m.get('h3_template') or '{}'))
                if instructions:payload['instructions']=instructions
                if m['effort']!='none' or m['model'].startswith('gpt-6'):payload['reasoning']={'effort':m['effort']}
                final=None;last_saved=0
                with httpx.Client(timeout=httpx.Timeout(900,connect=30),trust_env=False) as h:
                    with h.stream('POST',p['base_url'].rstrip('/')+'/responses',json=payload,headers={'Authorization':'Bearer '+p['api_key'],'Accept':'text/event-stream'}) as r:
                        if not r.is_success:
                            raw=r.read().decode(errors='replace')
                            try:
                                error=json.loads(raw).get('error',{})
                                detail=error.get('message',str(error)) if isinstance(error,dict) else str(error)
                            except Exception:detail='请稍后重试或检查云端连接'
                            raise ValueError(f'云端接口返回 {r.status_code}：{detail[:700]}')
                        if 'application/json' in r.headers.get('content-type',''):
                            final=json.loads(r.read());text=response_text(final)
                        else:
                            for event in response_events(r):
                                kind=event.get('type')
                                if kind in ('response.output_text.delta','response.refusal.delta'):
                                    text+=event.get('delta','')
                                    if time.monotonic()-last_saved>.25:
                                        change('UPDATE chat_messages SET content=?,updated=? WHERE id=?',(text,now(),mid));last_saved=time.monotonic()
                                elif kind=='response.completed':
                                    final=event.get('response',{});text=response_text(final) or text
                                elif kind in ('error','response.failed','response.incomplete'):
                                    final=event.get('response',event)
                                    if kind=='error':raise ValueError('云端生成失败：'+str(event.get('message','未知错误'))[:700])
                if not final:raise ValueError('云端连接提前结束；已保存收到的内容，可手动重试')
                if final.get('status') not in ('completed',None):
                    err=final.get('error') or final.get('incomplete_details') or final.get('status')
                    raise ValueError('回复未完整完成：'+json.dumps(err,ensure_ascii=False)[:700])
                if not text:raise ValueError('云端没有返回可显示的回复，请重试或降低思考强度')
                change("UPDATE chat_messages SET content=?,status='completed',error='',usage=?,updated=? WHERE id=?",(text,json.dumps(final.get('usage')),now(),mid))
        except Exception as exc:
            message=str(exc)
            if p and p.get('api_key'):message=message.replace(p['api_key'],'[已隐藏]')
            if isinstance(exc,httpx.HTTPError):message='连接云端失败或等待超时，已保存收到的内容，可稍后重试'
            change("UPDATE chat_messages SET content=?,status='failed',error=?,updated=? WHERE id=?",(text,message[:1000],now(),mid))
        finally:change('UPDATE chats SET updated=? WHERE id=?',(now(),m['chat']))

    @app.get('/api/assistant/models')
    def models(refresh:bool=False):return {'models':catalog(refresh),'default_model':'gpt-6.1-sol','default_effort':'medium'}

    @app.get('/api/assistant/h3-template')
    def h3_template():return template_catalog()

    @app.get('/api/chats')
    def chats(workspace:str='default'):
        one('SELECT id FROM workspaces WHERE id=?',(workspace,))
        return [chat_public(c) for c in rows('SELECT * FROM chats WHERE workspace=? ORDER BY updated DESC',(workspace,))]

    @app.post('/api/chats')
    def create_chat(body:dict):
        workspace=body.get('workspace','default');one('SELECT id FROM workspaces WHERE id=?',(workspace,))
        model=body.get('model','gpt-6.1-sol');effort=body.get('effort','medium');selection(model,effort)
        template=template_settings(body.get('h3_template'))
        cid=uid();change('INSERT INTO chats (id,workspace,title,model,effort,created,updated,h3_template) VALUES(?,?,?,?,?,?,?,?)',(cid,workspace,'新对话',model,effort,now(),now(),json.dumps(template,ensure_ascii=False)))
        return chat_public(one('SELECT * FROM chats WHERE id=?',(cid,)))

    @app.get('/api/chats/{cid}')
    def get_chat(cid:str):
        chat=one('SELECT * FROM chats WHERE id=?',(cid,))
        return {'chat':chat_public(chat),'messages':messages(cid)}

    @app.put('/api/chats/{cid}')
    def save_chat(cid:str,body:dict):
        chat=one('SELECT * FROM chats WHERE id=?',(cid,));model=body.get('model',chat['model']);effort=body.get('effort',chat['effort'])
        selection(model,effort)
        template=template_settings(body.get('h3_template',json.loads(chat.get('h3_template') or '{}')))
        change('UPDATE chats SET model=?,effort=?,h3_template=? WHERE id=?',(model,effort,json.dumps(template,ensure_ascii=False),cid))
        return chat_public(one('SELECT * FROM chats WHERE id=?',(cid,)))

    @app.post('/api/chats/{cid}/messages')
    def send(cid:str,body:dict):
        chat=one('SELECT * FROM chats WHERE id=?',(cid,));model=body.get('model',chat['model']);effort=body.get('effort',chat['effort']);selection(model,effort)
        template=template_settings(body.get('h3_template',json.loads(chat.get('h3_template') or '{}')))
        content=body.get('content','');retry=body.get('retry',False)
        if not retry and (not isinstance(content,str) or not content.strip() or len(content)>60000):raise HTTPException(400,'请输入消息，单条最多60000字')
        with connect() as db:
            db.execute('BEGIN IMMEDIATE')
            past=[dict(m) for m in db.execute('SELECT * FROM chat_messages WHERE chat=? ORDER BY seq',(cid,))]
            if any(m['status'] in ('queued','running') for m in past):raise HTTPException(409,'这条对话还在回复中，请等待完成')
            if retry:
                if not past or past[-1]['role']!='assistant' or past[-1]['status'] not in ('failed','interrupted'):raise HTTPException(400,'没有可重试的回复')
                if 'h3_template' not in body:template=template_settings(json.loads(past[-1].get('h3_template') or '{}'))
                mid=past[-1]['id'];past=past[:-1]
                db.execute("UPDATE chat_messages SET content='',model=?,effort=?,status='queued',error='',usage=NULL,updated=?,h3_template=? WHERE id=?",(model,effort,now(),json.dumps(template,ensure_ascii=False),mid))
            else:
                seq=past[-1]['seq']+1 if past else 0;user={'role':'user','content':content,'status':'completed'}
                if sum(len(m['content']) for m in past)+len(content)>500000:raise HTTPException(400,'这条对话较长，请新建对话后继续；历史内容已保存')
                db.execute('INSERT INTO chat_messages (id,chat,seq,role,content,model,effort,status,error,usage,created,updated,h3_template) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',(uid(),cid,seq,'user',content,model,effort,'completed','','null',now(),now(),json.dumps(template,ensure_ascii=False)))
                past.append(user);mid=uid()
                db.execute('INSERT INTO chat_messages (id,chat,seq,role,content,model,effort,status,error,usage,created,updated,h3_template) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',(mid,cid,seq+1,'assistant','',model,effort,'queued','','null',now(),now(),json.dumps(template,ensure_ascii=False)))
            history=[{'role':m['role'],'content':m['content']} for m in past if m['status']=='completed']
            title=chat['title']
            if title=='新对话':title=next((m['content'].strip().splitlines()[0][:48] for m in past if m['role']=='user'),'新对话')
            db.execute('UPDATE chats SET title=?,model=?,effort=?,updated=?,h3_template=? WHERE id=?',(title,model,effort,now(),json.dumps(template,ensure_ascii=False),cid))
        threading.Thread(target=run_message,args=(mid,history),daemon=True,name='chat-'+mid[:8]).start()
        return {'id':mid}

    def exported(workspace):
        return [{'chat':c,'messages':messages(c['id'])} for c in chats(workspace)]
    return initialize,exported
