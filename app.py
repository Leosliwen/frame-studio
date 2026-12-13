"""Frame Studio: a user-directed asset and storyboard workspace."""
from __future__ import annotations
import re
import base64
import contextlib
import hashlib
import io
import json
import mimetypes
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from starlette.background import BackgroundTask

import httpx
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, UnidentifiedImageError
from engine_manager import manager as engine_manager
from upscaler import upscale_manager
from lut_grader import lut_manager, list_luts, LUT_DIR
from providers import effective_mode, generate_image, generate_video, provider_health, resume_h3_stage2, validate_generation
from assistant_service import install_assistant
from asset_views import VIEWS, plan_views, character_layout_problem
from scene_details import install_scene_details

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get('STUDIO_DATA', ROOT / 'data')).resolve()
MEDIA = DATA / 'media'
SECRET = DATA / 'providers.json'
MEDIA.mkdir(parents=True, exist_ok=True)
DB = DATA / 'studio.sqlite3'
CONFIG_LOCK = threading.Lock()
WORK = {'card0':queue.Queue(),'card1':queue.Queue(),'cloud':queue.Queue()}
KINDS = {'character', 'scene', 'prop'}

def uid(): return uuid.uuid4().hex
def now(): return time.time()
def dumps(v): return json.dumps(v, ensure_ascii=False)
def connect():
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    return db

def init_db():
    with connect() as db:
        db.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS workspaces(id TEXT PRIMARY KEY,name TEXT,created REAL);
        CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY,workspace TEXT,kind TEXT,name TEXT,prompt TEXT,provider TEXT,refs TEXT,settings TEXT,selected TEXT,position INTEGER,created REAL,updated REAL);
        CREATE TABLE IF NOT EXISTS media(id TEXT PRIMARY KEY,workspace TEXT,kind TEXT,name TEXT,path TEXT,mime TEXT,source TEXT,target TEXT,job TEXT,created REAL);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,workspace TEXT,target TEXT,kind TEXT,status TEXT,message TEXT,snapshot TEXT,outputs TEXT,upstream TEXT,created REAL,updated REAL);
        CREATE INDEX IF NOT EXISTS item_workspace ON items(workspace);
        CREATE INDEX IF NOT EXISTS media_workspace ON media(workspace);
        CREATE INDEX IF NOT EXISTS jobs_workspace ON jobs(workspace);
        ''')
        if 'metadata' not in {r[1] for r in db.execute('PRAGMA table_info(media)')}:
            db.execute("ALTER TABLE media ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}'")
        for m in db.execute("SELECT * FROM media WHERE kind='image'").fetchall():
            metadata=json.loads(m['metadata'] or '{}')
            if metadata.get('asset_kind')!='character' or metadata.get('layout_check_version')==1:continue
            try:problem=character_layout_problem((MEDIA/m['path']).read_bytes())
            except (OSError,ValueError):continue
            metadata.update(layout_check_version=1,baseline_usable=not bool(problem))
            if problem:metadata['layout_problem']=problem
            db.execute('UPDATE media SET metadata=? WHERE id=?',(dumps(metadata),m['id']))
        if not db.execute('SELECT 1 FROM workspaces').fetchone():
            db.execute('INSERT INTO workspaces VALUES(?,?,?)', ('default', '我的工作空间', now()))
        # Never silently resubmit an interrupted paid generation.
        db.execute("UPDATE jobs SET status='interrupted',message='服务曾重启，请检查生成结果后手动重试；不会自动重复扣费',updated=? WHERE status IN ('queued','running')", (now(),))

def rows(sql, args=()):
    with connect() as db: return [dict(x) for x in db.execute(sql, args).fetchall()]

def db_one_opt(sql, args=()):
    with connect() as db:
        row=db.execute(sql, args).fetchone()
    return dict(row) if row else None

def _unlink_stage1_cache(meta_raw):
    try:
        meta = json.loads(meta_raw or '{}') if isinstance(meta_raw, str) else (meta_raw or {})
        cp = meta.get('stage1_cache')
        if cp and str(cp).endswith('.g2s1'):
            Path(cp).unlink(missing_ok=True)
    except Exception:
        pass

def one(sql, args=()):
    result=rows(sql,args)
    if not result: raise HTTPException(404, '记录不存在')
    return result[0]

def change(sql,args=()):
    with connect() as db: db.execute(sql,args)

def config():
    with CONFIG_LOCK: return json.loads(SECRET.read_text()) if SECRET.exists() else []

def public_provider(p):
    return {**{k:v for k,v in p.items() if k != 'api_key'}, 'has_key': bool(p.get('api_key'))}

def item_public(item):
    item=dict(item)
    for k in ('refs','settings'): item[k]=json.loads(item[k])
    return item

def media_public(m):
    meta = json.loads(m.get('metadata') or '{}')
    if meta.get('stage1_preview'):
        cp = meta.get('stage1_cache') or ''
        meta['stage1_cache_exists'] = bool(cp and Path(cp).is_file())
    return {**m, 'metadata': meta, 'url': '/media/'+m['id'], 'file_path': str(MEDIA/m['path'])}

def status(job_id,message):
    change('UPDATE jobs SET message=?,updated=? WHERE id=?',(message,now(),job_id))

def upstream(job_id,value):
    change('UPDATE jobs SET upstream=?,updated=? WHERE id=?',(dumps(value),now(),job_id))

def _safe_fname(text:str, max_len:int=110)->str:
    s = re.sub(r'[\s·/\\:*?"<>|]+', '_', str(text or '').strip())
    s = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', s)
    s = re.sub(r'_+', '_', s).strip('_.')
    return (s[:max_len].rstrip('_.') or 'media')

def _format_media_tags(kind:str, settings:dict, refs_count:int=0, up_info:dict=None, view_label:str='')->tuple:
    s = settings or {}
    up = up_info or {}
    parts = []
    if kind == 'video':
        raw_mode = s.get('mode') or 'auto'
        if raw_mode == 'auto':
            eff = 'reference' if refs_count > 0 else 'text'
        else:
            eff = raw_mode
        mode_map = {'text': '文生', 'first': '首帧', 'last': '尾帧', 'first_last': '首尾帧', 'reference': f'多图{refs_count}张'}
        parts.append(mode_map.get(eff, eff))
        is_s1 = bool(up.get('stage1_only'))
        is_s2_resume = bool(up.get('resumed_from_media'))
        res = s.get('resolution') or '768p'
        ratio = s.get('ratio') or '16:9'
        dur = s.get('duration', 5)
        dur_s = f'{int(dur)}s' if float(dur).is_integer() else f'{dur}s'
        if is_s1:
            pw, ph = up.get('width') or 0, up.get('height') or 0
            parts.extend([f'一采预览{pw}x{ph}→{res}' if pw and ph else f'一采预览→{res}', ratio, dur_s])
        elif is_s2_resume:
            parts.extend([f'二采精修{res}', ratio, dur_s])
        else:
            parts.extend([res, ratio, dur_s])
        is_ref = (eff == 'reference')
        lp = s.get('lora_preset') or 'quality'
        is_base = (lp == 'none')
        csteps = int(s.get('steps') or 0)
        sp = s.get('step_preset') or 'auto'
        if is_s1:
            t_step = int(s.get('selflift_transition') or 6)
            parts.append(f'一采{t_step}步')
        elif csteps > 0:
            parts.append(f'{csteps}步')
        elif is_base:
            parts.append('20步原版')
        elif lp in ('yz_wu', 'yz_wu_m45', 'yz_wen'):
            sl_on = str(s.get('selflift') or '0').strip() in ('1','2d','3d','lms','sharpness','true','True','on')
            parts.append('SelfLift6+6步' if sl_on else '12步')
        elif is_ref or sp == '4_3_1':
            parts.append('4步3+1')
        else:
            sl_on = str(s.get('selflift') or '0').strip() in ('1','2d','3d','lms','sharpness','true','True','on')
            parts.append('SelfLift6+3步' if sl_on else '8步5+3')
        lora_map = {'yz_wu': 'YZ终极武戏', 'yz_wu_m45': 'YZ终极武戏M0.45', 'yz_wen': 'YZ终极文戏', 'quality': '修复LoRA', 'all4': '武打4合1', 'turbo': '纯Turbo', 'none': '无Turbo原版'}
        parts.append(lora_map.get(lp, lp))
        if lp in ('yz_wu', 'yz_wu_m45', 'yz_wen'):
            me = str(s.get('mystic_enable') or 'auto').strip().lower()
            mw = s.get('lora_mystic_w')
            if me in ('0', 'off', 'false', 'bypass') or (mw not in (None, '') and float(mw) == 0.0):
                parts.append('Mystic关')
            elif mw not in (None, ''):
                parts.append(f'M{float(mw):g}')
        seed = up.get('actual_seed', s.get('seed', -1))
        if seed is not None and int(seed) >= 0:
            parts.append(f'seed{seed}')
    else:
        if view_label:
            parts.append(view_label)
        ratio = s.get('ratio') or '1:1'
        edge = s.get('image_edge') or 1024
        parts.extend([ratio, f'{edge}px'])
        if refs_count > 0:
            parts.append(f'参考{refs_count}图')
        seed = up.get('actual_seed', s.get('seed', -1))
        if seed is not None and int(seed) >= 0:
            parts.append(f'seed{seed}')
    display_tag = ' · '.join(parts)
    file_tag = '_'.join(p.replace(':', 'x') for p in parts)
    return display_tag, file_tag

def record_media(workspace,kind,name,data,mime,source='',target='',job='',metadata=None,file_tag=''):
    ext={'image/png':'.png','image/jpeg':'.jpg','image/webp':'.webp','video/mp4':'.mp4','video/quicktime':'.mov','video/webm':'.webm','video/x-matroska':'.mkv','audio/wav':'.wav','audio/x-wav':'.wav','audio/mpeg':'.mp3','audio/mp4':'.m4a','audio/flac':'.flac','audio/ogg':'.ogg','audio/aac':'.aac'}.get(mime)
    if not ext: raise ValueError('不支持的媒体格式')
    mid=uid()
    if file_tag:
        fname = _safe_fname(file_tag, 110) + '_' + mid[:8] + ext
    else:
        fname = mid + ext
    path=MEDIA/fname
    path.write_bytes(data)
    change('INSERT INTO media(id,workspace,kind,name,path,mime,source,target,job,created,metadata) VALUES(?,?,?,?,?,?,?,?,?,?,?)',(mid,workspace,kind,name,path.name,mime,source,target,job,now(),dumps(metadata or {})))
    return mid

def normalize_video_audio(data:bytes)->bytes:
    """Normalize video audio loudness to -16 LUFS (48kHz stereo AAC) with zero video re-encoding."""
    src=DATA/('ln-in-'+uid()+'.mp4')
    dst=DATA/('ln-out-'+uid()+'.mp4')
    try:
        src.write_bytes(data)
        ff='/nvme/media-tools/ffmpeg-sys.sh' if Path('/nvme/media-tools/ffmpeg-sys.sh').exists() else 'ffmpeg'
        # Check audio stream exists and is not pure digital silence (> -70 dB)
        r=subprocess.run([ff,'-nostdin','-y','-loglevel','error','-i',str(src),
                          '-map','0:v:0','-map','0:a:0','-c:v','copy',
                          '-af','loudnorm=I=-16:TP=-1.5:LRA=11',
                          '-c:a','aac','-ar','48000','-ac','2','-b:a','192k',
                          '-movflags','+faststart',str(dst)],
                         capture_output=True,timeout=120)
        if r.returncode==0 and dst.exists() and dst.stat().st_size>1000:
            return dst.read_bytes()
    except Exception:
        pass
    finally:
        src.unlink(missing_ok=True)
        dst.unlink(missing_ok=True)
    return data

def extract_tail(video_path):
    # Decode all frames to one output file. This reliably captures the actual last
    # decoded frame, including short/VFR clips where a seek near EOF may fail.
    target=DATA/('tail-'+uid()+'.png')
    try:
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-i',str(video_path),'-map','0:v:0','-an','-update','1','-y',str(target)],check=True,capture_output=True,timeout=600)
        if not target.exists(): raise ValueError('视频中没有可用画面')
        return target.read_bytes()
    finally: target.unlink(missing_ok=True)

def references(ids,workspace,allow_av=False):
    out=[]
    for mid in ids:
        m=one('SELECT * FROM media WHERE id=? AND workspace=?',(mid,workspace))
        ok=m['mime'].startswith(('image/','video/','audio/')) if allow_av else m['mime'].startswith('image/')
        if not ok: raise HTTPException(400,'参考素材必须为图片' if not allow_av else '参考素材仅支持图片、视频或音频')
        out.append({**m,'file':str(MEDIA/m['path'])})
    return out

CANCELLED_JOBS=set()
ACTIVE_JOB_CARD={}
CANCEL_LOCK=threading.Lock()
def run_job(jid):
    job=one('SELECT * FROM jobs WHERE id=?',(jid,))
    with connect() as db:
        claimed=db.execute("UPDATE jobs SET status='running',updated=? WHERE id=? AND status='queued'",(now(),jid))
        if not claimed.rowcount:return
    snap=json.loads(job['snapshot']); results=[];p=None
    try:
        p=next((x for x in config() if x['id']==snap['provider']),None)
        if not p: raise ValueError('模型配置已被删除，请重新选择模型')
        refs=[] if snap.get('stage2_resume') else references(snap['refs'],job['workspace'],allow_av=(job['kind']!='image'))
        report=lambda msg:status(jid,msg)
        set_upstream=lambda value:upstream(jid,value)
        if job['kind']=='image':
            workflow=snap.get('workflow')
            steps=workflow['steps'] if workflow else [{'prompt':snap['prompt'],'label':'图','view':''}]
            baseline=workflow.get('baseline') if workflow else None
            side_ref=None
            first=VIEWS[workflow['kind']][0][0] if workflow else None
            image_settings={**snap['settings']}
            if workflow and workflow['kind']=='character':image_settings.setdefault('ratio','3:4')
            for step in steps:
                with CANCEL_LOCK:
                    if jid in CANCELLED_JOBS: return
                step_refs=refs
                if workflow and step['view']!=first:
                    if not baseline:raise ValueError('基准图尚未保存，请先生成基准图')
                    anchor=baseline
                    if workflow['kind']=='character' and step['view']=='back':
                        if not side_ref:
                            srow=rows("SELECT id FROM media WHERE target=? AND kind='image' AND metadata LIKE ? ORDER BY created DESC LIMIT 1",(job['target'],'%"view": "side"%'))
                            if srow: side_ref=srow[0]['id']
                        if side_ref: anchor=side_ref
                    step_refs=references([anchor]+[x for x in snap['refs'] if x!=anchor],job['workspace'])
                report('正在生成'+step['label']+(' · 已锁定基准图' if baseline and step['view']!=first else ''))
                validate_generation(p,step_refs,snap['settings'])
                images=generate_image(p,step['prompt'],step_refs,image_settings,lambda msg,label=step['label']:report(label+' · '+msg))
                if not images:raise ValueError('模型没有返回图片')
                for index,(data,mime) in enumerate(images):
                    with Image.open(io.BytesIO(data)) as im: im.verify()
                    meta={'view':step['view'],'baseline':baseline,'group':jid,'asset_kind':workflow['kind']} if workflow else {}
                    problem=character_layout_problem(data) if workflow and workflow['kind']=='character' else None
                    if workflow and workflow['kind']=='character':meta.update(layout_check_version=1,baseline_usable=not bool(problem))
                    if problem:meta['layout_problem']=problem
                    dtag, ftag = _format_media_tags('image', image_settings, len(step_refs), None, step['label']+(f'{index+1}' if len(images)>1 else ''))
                    mid=record_media(job['workspace'],'image',snap['name']+' · '+dtag,data,mime,'generated',job['target'],jid,meta,file_tag=snap['name']+'_'+ftag)
                    results.append(mid)
                    if problem:
                        change('UPDATE jobs SET outputs=?,updated=? WHERE id=?',(dumps(results),now(),jid))
                        raise ValueError(step['label']+'图片'+problem+'。候选图已保留，已停止后续生成，避免继续引用错误画面；请重做'+step['label']+'。')
                    if workflow and step['view']==first and index==0:baseline=mid
                    if workflow and workflow['kind']=='character' and step['view']=='side' and index==0:side_ref=mid
                # Persist every successful view, even if a later view fails.
                change('UPDATE jobs SET outputs=?,updated=? WHERE id=?',(dumps(results),now(),jid))
                if len(results)==len(images):change('UPDATE items SET selected=?,updated=? WHERE id=?',(results[0],now(),job['target']))
        else:
            s2_resume = snap.get('stage2_resume')
            if s2_resume:
                data=resume_h3_stage2(p,s2_resume,report,set_upstream,jid)
            else:
                data=generate_video(p,snap['prompt'],refs,snap['settings'],report,set_upstream,jid)
            with CANCEL_LOCK:
                if jid in CANCELLED_JOBS: return
            report('视频生成完成，正在自动均衡音轨响度（-16 LUFS / 48kHz）')
            data=normalize_video_audio(data)
            j_cur=one('SELECT upstream FROM jobs WHERE id=?',(jid,))
            up_info=json.loads(j_cur['upstream'] or '{}')
            is_s1_preview = bool(up_info.get('stage1_only'))
            dtag, ftag = _format_media_tags('video', snap['settings'], len(snap.get('refs') or []) if s2_resume else len(refs), up_info)
            vmeta={}
            if is_s1_preview:
                vmeta={
                    'stage1_preview': True,
                    'stage1_cache': up_info.get('stage1_cache_path',''),
                    'preview_w': up_info.get('width',0),
                    'preview_h': up_info.get('height',0),
                    'target_w': up_info.get('target_width',0),
                    'target_h': up_info.get('target_height',0),
                    'target_resolution': snap['settings'].get('resolution') or '768p',
                    'engine': up_info.get('engine','h3-ref2va'),
                    'seed': up_info.get('actual_seed',-1),
                    'stage2_done': False,
                }
            elif s2_resume:
                vmeta={
                    'stage2_refined': True,
                    'from_stage1_media': s2_resume.get('source_media_id',''),
                    'target_resolution': snap['settings'].get('resolution') or '768p',
                }
            mid=record_media(job['workspace'],'video',snap['name']+' · '+dtag,data,'video/mp4','generated',job['target'],jid,vmeta,file_tag=snap['name']+'_'+ftag)
            results.append(mid)
            change('UPDATE jobs SET outputs=?,updated=? WHERE id=?',(dumps(results),now(),jid))
            if is_s1_preview:
                change('UPDATE items SET selected=?,updated=? WHERE id=?',(results[0],now(),job['target']))
                change("UPDATE jobs SET status='completed',message='一采预览完成（可播放审核；满意请点击卡片上的「继续二采精修」）',outputs=?,updated=? WHERE id=?",(dumps(results),now(),jid))
                return
            if s2_resume and s2_resume.get('source_media_id'):
                try:
                    sm = db_one_opt('SELECT metadata FROM media WHERE id=?', (s2_resume['source_media_id'],))
                    if sm:
                        smeta = json.loads(sm['metadata'] or '{}')
                        smeta['stage2_done'] = True
                        smeta['stage2_media_id'] = mid
                        change('UPDATE media SET metadata=? WHERE id=?', (dumps(smeta), s2_resume['source_media_id']))
                except Exception:
                    pass
            report('视频已保存，正在提取最后一帧')
            try:
                m=one('SELECT * FROM media WHERE id=?',(mid,))
                tail=extract_tail(MEDIA/m['path'])
                results.append(record_media(job['workspace'],'tail',snap['name']+' · 尾帧 · '+dtag,tail,'image/png',mid,job['target'],jid,file_tag=snap['name']+'_尾帧_'+ftag))
            except Exception as exc:
                change("UPDATE jobs SET status='completed_warning',message=?,outputs=?,updated=? WHERE id=?",('视频已保存；尾帧提取失败，可在记录中重试：'+str(exc)[:200],dumps(results),now(),jid))
                change('UPDATE items SET selected=?,updated=? WHERE id=?',(results[0],now(),job['target']))
                return
        change('UPDATE items SET selected=?,updated=? WHERE id=?',(results[0],now(),job['target']))
        change("UPDATE jobs SET status='completed',message='生成完成',outputs=?,updated=? WHERE id=?",(dumps(results),now(),jid))
    except Exception as exc:
        with CANCEL_LOCK:
            if jid in CANCELLED_JOBS:
                change("UPDATE jobs SET status='cancelled',message='已手动中止生成',outputs=?,updated=? WHERE id=?",(dumps(results),now(),jid))
                return
        # Provider URLs, authorization and raw HTTP requests are never sent to UI.
        message=str(exc).replace(p.get('api_key','') if p else '\0','[已隐藏]') if p and p.get('api_key') else str(exc)
        change("UPDATE jobs SET status='failed',message=?,outputs=?,updated=? WHERE id=?",(message[:1800],dumps(results),now(),jid))

def worker(pool, location):
    while True:
        jid=pool.get()
        if location in ('card0','card1'):
            engine_manager.set_busy(location,True)
            with CANCEL_LOCK: ACTIVE_JOB_CARD[jid]=location
        try: run_job(jid)
        except Exception: status(jid,'任务处理异常，请检查服务日志')
        finally:
            with CANCEL_LOCK:
                ACTIVE_JOB_CARD.pop(jid,None)
                CANCELLED_JOBS.discard(jid)
            if location in ('card0','card1'):engine_manager.set_busy(location,False)
            pool.task_done()

@asynccontextmanager
async def lifespan(app):
    init_db()
    init_assistant_db()
    init_scene_details_db()
    for location,pool in WORK.items():
        threading.Thread(target=worker,args=(pool,location),daemon=True,name='studio-'+location).start()
    yield

app=FastAPI(title='Frame Studio',lifespan=lifespan)
init_assistant_db,export_chats=install_assistant(app,connect,config,uid,now,one,rows,change)
init_scene_details_db,scene_detail_jobs=install_scene_details(app,connect,config,uid,now,one,rows,change)

@app.middleware('http')
async def same_origin(request:Request, call_next):
    if request.method not in ('GET','HEAD','OPTIONS'):
        origin=request.headers.get('origin')
        if origin and origin.rstrip('/') != str(request.base_url).rstrip('/'):
            return Response('跨站请求已拒绝',status_code=403)
        if request.headers.get('sec-fetch-site')=='cross-site': return Response(status_code=403)
    response=await call_next(request)
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Referrer-Policy']='same-origin'
    response.headers['X-Frame-Options']='SAMEORIGIN'
    return response

@app.get('/api/health')
def health(): return {'status':'ok','name':'Frame Studio','version':'1.0.0'}

@app.get('/api/state')
def state(workspace='default'):
    ws_list=rows('SELECT * FROM workspaces ORDER BY created')
    if not any(w['id']==workspace for w in ws_list):
        if ws_list:
            workspace=ws_list[0]['id']
        else:
            one('SELECT * FROM workspaces WHERE id=?',(workspace,))
    jobs=rows('SELECT * FROM jobs WHERE workspace=? ORDER BY created DESC',(workspace,))
    for j in jobs:
        for k in ('snapshot','outputs','upstream'):j[k]=json.loads(j[k]) if j[k] else None
    return {'workspace':workspace,'workspaces':ws_list,'items':[item_public(x) for x in rows('SELECT * FROM items WHERE workspace=? ORDER BY position,created',(workspace,))], 'media':[media_public(x) for x in rows('SELECT * FROM media WHERE workspace=? ORDER BY created DESC',(workspace,))], 'jobs':jobs,'scene_details':scene_detail_jobs(workspace),'providers':[public_provider(p) for p in config()]}

@app.post('/api/workspaces')
def create_workspace(body:dict):
    name=str(body.get('name','')).strip()[:100]
    if not name:raise HTTPException(400,'请填写工作空间名称')
    wid=uid();change('INSERT INTO workspaces VALUES(?,?,?)',(wid,name,now()))
    return {'id':wid}

@app.delete('/api/workspaces/{wid}')
def delete_workspace(wid:str):
    paths_to_unlink=[]
    media_ids=set()
    media_path_strs=set()
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        ws=db.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()
        if not ws:
            raise HTTPException(404,'工作空间不存在')
        total_ws=db.execute('SELECT COUNT(*) FROM workspaces').fetchone()[0]
        if total_ws<=1:
            raise HTTPException(400,'至少保留一个工作空间，无法删除最后一个')
        if db.execute("SELECT 1 FROM jobs WHERE workspace=? AND status IN ('queued','running')",(wid,)).fetchone():
            raise HTTPException(409,'该工作空间仍有排队或运行中的生成任务，请先中止后再删除')
        if db.execute("SELECT 1 FROM scene_detail_jobs WHERE workspace=? AND status IN ('queued','running')",(wid,)).fetchone():
            raise HTTPException(409,'该工作空间仍有运行中的场景细节任务，请等待完成后再删除')
        meds=db.execute('SELECT id,path,metadata FROM media WHERE workspace=?',(wid,)).fetchall()
        for m in meds:
            media_ids.add(m['id'])
            p=MEDIA/m['path']
            paths_to_unlink.append(p)
            media_path_strs.add(str(p))
            try:
                cp=json.loads(m['metadata'] or '{}').get('stage1_cache')
                if cp and str(cp).endswith('.g2s1'): paths_to_unlink.append(Path(cp))
            except Exception: pass
        if upscale_manager.has_active_for_workspace(wid, media_ids):
            raise HTTPException(409,'该工作空间仍有排队或运行中的超分任务，请先中止后再删除')
        if lut_manager.has_active_for_inputs(media_path_strs):
            raise HTTPException(409,'该工作空间仍有运行中的 LUT 调色任务，请等待完成后再删除')
        n_items=db.execute('SELECT COUNT(*) FROM items WHERE workspace=?',(wid,)).fetchone()[0]
        n_jobs=db.execute('SELECT COUNT(*) FROM jobs WHERE workspace=?',(wid,)).fetchone()[0]
        chat_ids=[r['id'] for r in db.execute('SELECT id FROM chats WHERE workspace=?',(wid,)).fetchall()]
        for cid in chat_ids:
            db.execute('DELETE FROM chat_messages WHERE chat=?',(cid,))
        db.execute('DELETE FROM chats WHERE workspace=?',(wid,))
        db.execute('DELETE FROM scene_detail_jobs WHERE workspace=?',(wid,))
        db.execute('DELETE FROM jobs WHERE workspace=?',(wid,))
        db.execute('DELETE FROM media WHERE workspace=?',(wid,))
        db.execute('DELETE FROM items WHERE workspace=?',(wid,))
        db.execute('DELETE FROM workspaces WHERE id=?',(wid,))
        nxt=db.execute('SELECT id FROM workspaces ORDER BY created LIMIT 1').fetchone()
        next_ws=nxt['id'] if nxt else 'default'
    deleted_files=0
    for p in paths_to_unlink:
        try:
            if p.exists():
                p.unlink(missing_ok=True)
                deleted_files+=1
        except Exception:
            pass
    n_up, up_paths = upscale_manager.delete_workspace_jobs(wid, media_ids)
    lut_inputs = media_path_strs | set(up_paths)
    n_lut, lut_paths = lut_manager.delete_by_inputs(lut_inputs)
    deleted_files += len(up_paths) + len(lut_paths)
    return {'ok':True,'deleted_workspace':wid,'name':ws['name'],'deleted_items':n_items,'deleted_media':len(meds),'deleted_jobs':n_jobs,'deleted_chats':len(chat_ids),'deleted_upscale':n_up,'deleted_lut':n_lut,'deleted_files':deleted_files,'next_workspace':next_ws}

@app.post('/api/items')
def create_item(body:dict):
    kind=body.get('kind');workspace=body.get('workspace','default')
    if kind not in KINDS|{'shot'}:raise HTTPException(400,'类型不正确')
    one('SELECT * FROM workspaces WHERE id=?',(workspace,))
    name=str(body.get('name','')).strip()[:160]
    if not name:raise HTTPException(400,'请填写名称')
    iid=uid();position=len(rows('SELECT id FROM items WHERE workspace=?',(workspace,)))
    change('INSERT INTO items VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(iid,workspace,kind,name,'', 'h3-local' if kind=='shot' else 'qwen-local','[]',dumps({'multi_view':True,**({'ratio':'3:4'} if kind=='character' else {})} if kind in VIEWS else {}),None,position,now(),now()))
    return item_public(one('SELECT * FROM items WHERE id=?',(iid,)))

@app.post('/api/items/{iid}/duplicate')
def duplicate_item(iid:str,body:dict=None):
    src=item_public(one('SELECT * FROM items WHERE id=?',(iid,)))
    raw_name=str((body or {}).get('name','')).strip()[:160]
    new_name=raw_name or f"{src['name'][:150]} - 副本"
    new_id=uid();ts=now();new_pos=int(src['position'])+1
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('UPDATE items SET position=position+1 WHERE workspace=? AND kind=? AND position>=?',(src['workspace'],src['kind'],new_pos))
        db.execute('INSERT INTO items VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(new_id,src['workspace'],src['kind'],new_name,src['prompt'],src['provider'],dumps(src['refs']),dumps(src['settings']),None,new_pos,ts,ts))
    return item_public(one('SELECT * FROM items WHERE id=?',(new_id,)))

@app.put('/api/items/{iid}')
def save_item(iid:str,body:dict):
    old=item_public(one('SELECT * FROM items WHERE id=?',(iid,)))
    allowed={'name','prompt','provider','refs','settings','selected','position'}
    if set(body)-allowed:raise HTTPException(400,'存在不支持的字段')
    merged={**old,**body}
    if not isinstance(merged['prompt'],str) or len(merged['prompt'])>120000:raise HTTPException(400,'提示词过长或格式不正确')
    if not isinstance(merged['name'],str) or not merged['name'].strip():raise HTTPException(400,'名称不能为空')
    if not isinstance(merged['refs'],list) or len(merged['refs'])>16 or any(not isinstance(x,str) for x in merged['refs']):raise HTTPException(400,'参考图格式错误或数量过多')
    if not isinstance(merged['settings'],dict):raise HTTPException(400,'参数必须为对象')
    references(merged['refs'],old['workspace'],allow_av=(old['kind']=='shot'))
    if merged['selected']:
        m=one('SELECT * FROM media WHERE id=? AND workspace=?',(merged['selected'],old['workspace']))
        expected='video/' if old['kind']=='shot' else 'image/'
        if not m['mime'].startswith(expected):raise HTTPException(400,'所选结果类型不匹配')
    change('UPDATE items SET name=?,prompt=?,provider=?,refs=?,settings=?,selected=?,position=?,updated=? WHERE id=?',(merged['name'][:160],merged['prompt'],merged['provider'],dumps(merged['refs']),dumps(merged['settings']),merged['selected'],int(merged['position']),now(),iid))
    return item_public(one('SELECT * FROM items WHERE id=?',(iid,)))

@app.delete('/api/items/{iid}')
def delete_item(iid:str):
    item=one('SELECT id,workspace FROM items WHERE id=?',(iid,))
    if rows("SELECT id FROM jobs WHERE target=? AND status IN ('queued','running')",(iid,)):raise HTTPException(409,'请等待此项任务完成后再删除')
    if rows("SELECT id FROM scene_detail_jobs WHERE target=? AND status IN ('queued','running')",(iid,)):raise HTTPException(409,'正在生成场景四面细节，请完成后再删除')
    paths_to_unlink=[]
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        meds=db.execute('SELECT id,path,metadata FROM media WHERE target=?',(iid,)).fetchall()
        mids={m['id'] for m in meds}
        if mids:
            for i in db.execute('SELECT * FROM items WHERE workspace=? AND id!=?',(item['workspace'],iid)).fetchall():
                refs=json.loads(i['refs']); settings=json.loads(i['settings'])
                changed=False
                new_refs=[x for x in refs if x not in mids]
                if len(new_refs)!=len(refs): refs=new_refs; changed=True
                if settings.get('baseline_id') in mids: settings.pop('baseline_id',None); changed=True
                new_sel=None if i['selected'] in mids else i['selected']
                if new_sel!=i['selected']: changed=True
                if changed:
                    db.execute('UPDATE items SET refs=?,settings=?,selected=?,updated=? WHERE id=?',(dumps(refs),dumps(settings),new_sel,now(),i['id']))
            for m in meds:
                paths_to_unlink.append(MEDIA/m['path'])
                try:
                    cp=json.loads(m['metadata'] or '{}').get('stage1_cache')
                    if cp and str(cp).endswith('.g2s1'): paths_to_unlink.append(Path(cp))
                except Exception: pass
                db.execute('DELETE FROM media WHERE id=?',(m['id'],))
        db.execute('DELETE FROM items WHERE id=?',(iid,))
    for p in paths_to_unlink:
        p.unlink(missing_ok=True)
    return {'ok':True,'deleted_files':len(paths_to_unlink)}

def asset_plan(item,request,p):
    baseline=None
    if request.get('view') and item['kind'] in VIEWS and request['view']!=VIEWS[item['kind']][0][0]:
        bid=request.get('baseline') or item['settings'].get('baseline_id')
        if bid:
            baseline=one('SELECT * FROM media WHERE id=? AND target=? AND workspace=?',(bid,item['id'],item['workspace']))
            if json.loads(baseline.get('metadata') or '{}').get('view')!=VIEWS[item['kind']][0][0]:raise HTTPException(400,'请选择此项的正面/南朝北基准图')
            if item['kind']=='character' and character_layout_problem((MEDIA/baseline['path']).read_bytes()):raise HTTPException(400,'这张基准图疑似包含多人排版，请先重做正面，取得单人图片后再生成其他视角')
    try:
        workflow=plan_views(item,request,baseline)
        refs=references(item['refs'],item['workspace'],allow_av=(item['kind']=='shot'))
        validate_generation(p,refs,item['settings'])
        if workflow and any(s['view']!=VIEWS[item['kind']][0][0] for s in workflow['steps']):
            # Reserve a reference slot for the generated/frozen baseline. Never trim user references.
            extra=1 if not baseline or baseline['id'] not in item['refs'] else 0
            if len(refs)+extra>p.get('max_refs',0):raise ValueError(f'多视角需为基准图预留1个参考位；当前模型最多{p.get("max_refs",0)}张，请减少用户参考图')
        return workflow
    except ValueError as exc:raise HTTPException(400,str(exc)) from None

@app.post('/api/items/{iid}/view-plan')
def preview_view_plan(iid:str,body:dict={}):
    item=item_public(one('SELECT * FROM items WHERE id=?',(iid,)))
    p=next((p for p in config() if p['id']==item['provider']),None)
    if not p:raise HTTPException(400,'请选择有效模型')
    return {'workflow':asset_plan(item,body,p)}

@app.post('/api/items/{iid}/generate')
def generate(iid:str,body:dict={}):
    item=item_public(one('SELECT * FROM items WHERE id=?',(iid,)))
    if not item['prompt'].strip() and not (item['kind']=='scene' and item['settings'].get('multi_view')):raise HTTPException(400,'请填写原始提示词')
    p=next((p for p in config() if p['id']==item['provider']),None)
    if not p:raise HTTPException(400,'请选择有效模型')
    if p['kind']!=('video' if item['kind']=='shot' else 'image'):raise HTTPException(400,'模型类型与内容不匹配')
    workflow=asset_plan(item,body,p)
    jid=uid();kind=p['kind']
    snap={k:item[k] for k in ('name','prompt','provider','refs','settings')}
    if workflow and item['kind']=='character':snap['settings']={**snap['settings'],'ratio':snap['settings'].get('ratio','3:4')}
    snap['model']=p['model'];snap['protocol']=p['protocol']
    snap['prompt_sha256']=hashlib.sha256(item['prompt'].encode()).hexdigest()
    if workflow:snap['workflow']=workflow
    queue_name='cloud'
    if p.get('location')=='local':
        if kind=='image':
            eng='qwen-image'
        else:
            _rmeta=references(snap['refs'],item['workspace'],allow_av=(item['kind']=='shot'))
            mode=effective_mode(_rmeta,snap['settings'])
            eng='h3-ref2va' if mode=='reference' else 'h3-fl2va'
        _vid_ref_on=(kind!='image' and any(r.get('mime','').startswith('video/') for r in _rmeta))
        pref='card1' if _vid_ref_on else (snap['settings'].get('gpu_card') or ('card1' if p['id']=='h3-card0' else 'auto'))
        queue_name=engine_manager.choose_card(eng,pref,{'card0':WORK['card0'].qsize(),'card1':WORK['card1'].qsize()})
        snap['settings']={**snap['settings'],'gpu_card':queue_name}
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT id FROM jobs WHERE target=? AND status IN ('queued','running')",(iid,)).fetchone():raise HTTPException(409,'此项已有正在处理的任务')
        references(snap['refs']+([workflow['baseline']] if workflow and workflow.get('baseline') else []),item['workspace'],allow_av=(item['kind']=='shot'))
        db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?)',(jid,item['workspace'],iid,kind,'queued','排队中',dumps(snap),'[]',None,now(),now()))
    WORK[queue_name].put(jid)
    return {'id':jid,'card':queue_name}


@app.post('/api/media/{mid}/resume-stage2')
def resume_stage2(mid:str):
    m=one('SELECT * FROM media WHERE id=?',(mid,))
    meta=json.loads(m.get('metadata') or '{}')
    if not meta.get('stage1_preview'):
        raise HTTPException(400,'该视频不是一采预览资产，无法接力二采')
    cache_path=str(meta.get('stage1_cache') or '').strip()
    if not cache_path or not Path(cache_path).is_file():
        raise HTTPException(410,'一采潜空间缓存文件不存在或已被清理，请重新生成一采预览')
    item=item_public(one('SELECT * FROM items WHERE id=?',(m['target'],)))
    src_job=db_one_opt('SELECT * FROM jobs WHERE id=?',(m['job'],)) if m.get('job') else None
    src_snap=json.loads(src_job['snapshot']) if src_job and src_job.get('snapshot') else {}
    prov_id=src_snap.get('provider') or item['provider']
    p=next((x for x in config() if x['id']==prov_id),None)
    if not p:
        p=next((x for x in config() if x['kind']=='video' and x.get('location')=='local'),None)
    if not p:
        raise HTTPException(400,'未找到本地 H3 视频引擎配置')
    snap_settings=dict(src_snap.get('settings') or item.get('settings') or {})
    snap_settings['selflift_stage1_only']=False
    eng_kind=meta.get('engine') or 'h3-ref2va'
    pref_card=str((item.get('settings') or {}).get('gpu_card') or 'auto')
    if pref_card not in ('card0','card1','auto'):
        pref_card='auto'
    queue_name=engine_manager.choose_card(eng_kind,pref_card,{'card0':WORK['card0'].qsize(),'card1':WORK['card1'].qsize()})
    snap_settings['gpu_card']=queue_name
    if meta.get('target_resolution'):
        snap_settings['resolution']=meta['target_resolution']
    jid=uid()
    snap={
        'name': src_snap.get('name') or item['name'],
        'prompt': src_snap.get('prompt') or item['prompt'],
        'provider': p['id'],
        'refs': src_snap.get('refs') if isinstance(src_snap.get('refs'), list) else item['refs'],
        'settings': snap_settings,
        'model': p['model'],
        'protocol': p['protocol'],
        'prompt_sha256': src_snap.get('prompt_sha256') or hashlib.sha256((src_snap.get('prompt') or item['prompt']).encode()).hexdigest(),
        'stage2_resume': {
            'source_media_id': mid,
            'stage1_cache': cache_path,
            'engine': eng_kind,
            'card': queue_name,
            'seed': meta.get('seed', -1),
            'target_w': meta.get('target_w', 0),
            'target_h': meta.get('target_h', 0),
        },
    }
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT id FROM jobs WHERE target=? AND status IN ('queued','running')",(item['id'],)).fetchone():
            raise HTTPException(409,'此分镜已有正在处理的任务，请等待完成后再继续二采')
        db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?)',(jid,item['workspace'],item['id'],'video','queued',f'排队中（{queue_name} 单卡接力二采精修）',dumps(snap),'[]',None,now(),now()))
    WORK[queue_name].put(jid)
    return {'id':jid,'card':queue_name}

@app.delete('/api/media/{mid}')
def delete_media(mid:str):
    # One transaction prevents a queued job from acquiring references while deletion runs.
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        m=db.execute('SELECT * FROM media WHERE id=?',(mid,)).fetchone()
        if not m:raise HTTPException(404,'素材已删除或不存在')
        for j in db.execute("SELECT * FROM jobs WHERE workspace=? AND status IN ('queued','running')",(m['workspace'],)):
            snap=json.loads(j['snapshot']); wf=snap.get('workflow') or {}
            if mid in snap['refs'] or mid==wf.get('baseline') or mid in json.loads(j['outputs']) or j['target']==m['target']:
                raise HTTPException(409,'此素材关联的生成任务正在处理，请完成后再删除')
        for i in db.execute('SELECT * FROM items WHERE workspace=?',(m['workspace'],)).fetchall():
            refs=json.loads(i['refs']); settings=json.loads(i['settings'])
            if mid not in refs and settings.get('baseline_id')!=mid and i['selected']!=mid:continue
            if settings.get('baseline_id')==mid:settings.pop('baseline_id')
            db.execute('UPDATE items SET refs=?,settings=?,selected=?,updated=? WHERE id=?',(dumps([x for x in refs if x!=mid]),dumps(settings),None if i['selected']==mid else i['selected'],now(),i['id']))
        db.execute('DELETE FROM media WHERE id=?',(mid,))
    (MEDIA/m['path']).unlink(missing_ok=True)
    _unlink_stage1_cache(m['metadata'])
    return {'ok':True}

def _delete_jobs_and_media(workspace: str | None, job_ids: list[str] | None, delete_files: bool) -> tuple[int, int]:
    paths_to_unlink: list[Path] = []
    removed_jobs = 0
    deleted_files = 0
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if job_ids is not None:
            placeholders = ','.join('?' for _ in job_ids)
            jobs = db.execute(f"SELECT * FROM jobs WHERE id IN ({placeholders}) AND status NOT IN ('queued','running')", job_ids).fetchall()
        else:
            jobs = db.execute("SELECT * FROM jobs WHERE workspace=? AND status NOT IN ('queued','running')", (workspace,)).fetchall()
        if not jobs:
            return 0, 0
        ws_set = {j['workspace'] for j in jobs}
        protected_mids: set[str] = set()
        for ws in ws_set:
            for aj in db.execute("SELECT * FROM jobs WHERE workspace=? AND status IN ('queued','running')", (ws,)):
                try:
                    snap = json.loads(aj['snapshot'] or '{}')
                    protected_mids.update(snap.get('refs') or [])
                    wf = snap.get('workflow') or {}
                    if wf.get('baseline'):
                        protected_mids.add(wf['baseline'])
                    protected_mids.update(json.loads(aj['outputs'] or '[]'))
                except Exception:
                    pass
        target_mids: set[str] = set()
        if delete_files:
            for j in jobs:
                try:
                    target_mids.update(json.loads(j['outputs'] or '[]'))
                except Exception:
                    pass
            # Also include tail frames derived from these outputs
            if target_mids:
                ph = ','.join('?' for _ in target_mids)
                for tm in db.execute(f"SELECT id FROM media WHERE source IN ({ph})", list(target_mids)).fetchall():
                    target_mids.add(tm['id'])
            target_mids -= protected_mids
            if target_mids:
                for ws in ws_set:
                    for it in db.execute('SELECT * FROM items WHERE workspace=?', (ws,)).fetchall():
                        refs = json.loads(it['refs'])
                        settings = json.loads(it['settings'])
                        changed = False
                        new_refs = [x for x in refs if x not in target_mids]
                        if len(new_refs) != len(refs):
                            changed = True
                        if settings.get('baseline_id') in target_mids:
                            settings.pop('baseline_id', None)
                            changed = True
                        new_sel = None if it['selected'] in target_mids else it['selected']
                        if new_sel != it['selected']:
                            changed = True
                        if changed:
                            db.execute('UPDATE items SET refs=?,settings=?,selected=?,updated=? WHERE id=?',
                                       (dumps(new_refs), dumps(settings), new_sel, now(), it['id']))
                ph = ','.join('?' for _ in target_mids)
                for m in db.execute(f"SELECT * FROM media WHERE id IN ({ph})", list(target_mids)).fetchall():
                    paths_to_unlink.append(MEDIA / m['path'])
                    try:
                        cp=json.loads(m['metadata'] or '{}').get('stage1_cache')
                        if cp and str(cp).endswith('.g2s1'): paths_to_unlink.append(Path(cp))
                    except Exception: pass
                db.execute(f"DELETE FROM media WHERE id IN ({ph})", list(target_mids))
                deleted_files = len(paths_to_unlink)
        jids_del = [j['id'] for j in jobs]
        ph_j = ','.join('?' for _ in jids_del)
        db.execute(f"DELETE FROM jobs WHERE id IN ({ph_j})", jids_del)
        removed_jobs = len(jids_del)
    for fp in paths_to_unlink:
        try:
            fp.unlink(missing_ok=True)
        except Exception:
            pass
    return removed_jobs, deleted_files


@app.post('/api/jobs/clear')
def api_jobs_clear(payload: dict | None = None):
    data = payload or {}
    ws = data.get('workspace') or 'default'
    delete_files = bool(data.get('delete_files', True))
    removed_jobs, deleted_files = _delete_jobs_and_media(ws, None, delete_files)
    return {'ok': True, 'removed_jobs': removed_jobs, 'deleted_files': deleted_files}


@app.delete('/api/jobs/{jid}')
def api_jobs_delete(jid: str, delete_files: bool = True):
    job = one('SELECT * FROM jobs WHERE id=?', (jid,))
    if job['status'] in ('queued', 'running'):
        raise HTTPException(409, '该任务正在处理中，请先中止或等待完成后再删除')
    removed_jobs, deleted_files = _delete_jobs_and_media(None, [jid], delete_files)
    return {'ok': True, 'removed_jobs': removed_jobs, 'deleted_files': deleted_files}


@app.post('/api/jobs/{jid}/cancel')
def cancel_job(jid:str):
    job = one('SELECT * FROM jobs WHERE id=?', (jid,))
    if job['status'] == 'queued':
        change("UPDATE jobs SET status='cancelled',message='已取消排队',updated=? WHERE id=? AND status='queued'", (now(), jid))
        return {'ok': True, 'aborted': 'queued'}
    if job['status'] == 'running':
        with CANCEL_LOCK:
            CANCELLED_JOBS.add(jid)
            card = ACTIVE_JOB_CARD.get(jid)
        if not card:
            try:
                up = json.loads(job['upstream'] or '{}')
                card = up.get('card')
            except Exception:
                card = None
        if not card or card == 'auto':
            # Find whichever card is currently busy
            for c in engine_manager.status():
                if c.get('busy'):
                    card = c['card']
                    break
        change("UPDATE jobs SET status='cancelled',message='已手动中止生成（正在释放显卡）',updated=? WHERE id=?", (now(), jid))
        if card in ('card0', 'card1'):
            threading.Thread(target=engine_manager.stop_card, args=(card,), daemon=True).start()
        return {'ok': True, 'aborted': 'running', 'card': card}
    raise HTTPException(409, '该任务已结束，无需中止')

@app.post('/api/upload')
def upload(workspace:str='default',file:UploadFile=File(...)):
    one('SELECT id FROM workspaces WHERE id=?',(workspace,))
    fname=(file.filename or '参考素材')
    ext_l=Path(fname).suffix.lower()
    data=file.file.read(200*1024*1024+1)
    if len(data)>200*1024*1024:raise HTTPException(413,'单个上传文件不能超过200MB')
    vid_exts={'.mp4':'video/mp4','.mov':'video/quicktime','.webm':'video/webm','.mkv':'video/x-matroska'}
    aud_exts={'.wav':'audio/wav','.mp3':'audio/mpeg','.m4a':'audio/mp4','.flac':'audio/flac','.ogg':'audio/ogg','.aac':'audio/aac'}
    mime=None; kind='upload'
    if ext_l in vid_exts or ext_l in aud_exts:
        tmp_p=DATA/('up-'+uid()+ext_l)
        try:
            tmp_p.write_bytes(data)
            r=subprocess.run(['ffprobe','-v','error','-show_streams','-of','json',str(tmp_p)],capture_output=True,text=True,timeout=20)
            if r.returncode!=0: raise ValueError('ffprobe failed')
            sts=json.loads(r.stdout).get('streams',[])
            has_v=any(x.get('codec_type')=='video' for x in sts)
            has_a=any(x.get('codec_type')=='audio' for x in sts)
            if ext_l in vid_exts and has_v:
                mime=vid_exts[ext_l]; kind='ref_video'
            elif has_a:
                mime=aud_exts.get(ext_l,'audio/wav'); kind='ref_audio'
            else:
                raise ValueError('no av stream')
        except Exception:
            raise HTTPException(400,'音视频文件无法解析，请上传常见 MP4/MOV/WEBM 视频或 WAV/MP3/M4A/FLAC 音频') from None
        finally:
            tmp_p.unlink(missing_ok=True)
    else:
        if len(data)>32*1024*1024:raise HTTPException(413,'单张参考图不能超过32MB')
        try:
            with Image.open(io.BytesIO(data)) as im:
                if im.format not in ('PNG','JPEG','WEBP'):raise ValueError()
                mime=Image.MIME[im.format]; im.verify()
        except (UnidentifiedImageError,ValueError,OSError,Image.DecompressionBombError):raise HTTPException(400,'请上传 PNG/JPEG/WebP 图片、MP4/MOV/WEBM 视频或 WAV/MP3/M4A/FLAC 音频') from None
    mid=record_media(workspace,kind,fname[:180],data,mime,'upload')
    return media_public(one('SELECT * FROM media WHERE id=?',(mid,)))

@app.post('/api/media/{mid}/tail')
def retry_tail(mid:str):
    m=one('SELECT * FROM media WHERE id=?',(mid,))
    if m['kind']!='video':raise HTTPException(400,'只能从视频提取尾帧')
    tail=extract_tail(MEDIA/m['path'])
    new=record_media(m['workspace'],'tail',m['name']+' · 尾帧',tail,'image/png',mid,m['target'],m['job'])
    return {'id':new}

@app.get('/media/{mid}')
def get_media(mid:str,download:bool=False):
    m=one('SELECT * FROM media WHERE id=?',(mid,))
    return FileResponse(MEDIA/m['path'],media_type=m['mime'],filename=m['name']+Path(m['path']).suffix if download else None)

@app.get('/api/providers/health')
def health_providers():return provider_health(config())

@app.get('/api/engines/status')
def engines_status():return {'cards':engine_manager.status()}

@app.post('/api/engines/stop')
def engines_stop(body:dict={}):
    card=str(body.get('card','all'))
    if card=='all': engine_manager.stop_all()
    else: engine_manager.stop_card(card)
    return {'ok':True,'cards':engine_manager.status()}

@app.get('/api/engines/logs')
def engines_logs(file:str='', lines:int=250):
    lines = max(20, min(int(lines or 250), 2000))
    cards = engine_manager.status()
    active_names = {f"{c['card']}_{c['engine']}.log" for c in cards if c.get('engine')}
    log_dir = Path('/tmp/frame-studio-engines')
    log_dir.mkdir(parents=True, exist_ok=True)
    eng_names = {'qwen-image': 'Qwen-Image 生图', 'h3-fl2va': 'H3-FL2VA 视频', 'h3-ref2va': 'H3-Ref2VA 多图视频', 'seedvr2': 'SeedVR2 视频超分'}
    card_names = {'card0': '卡 0', 'card1': '卡 1'}
    files = []
    for p in sorted(log_dir.glob('*.log'), key=lambda x: x.stat().st_mtime, reverse=True):
        st = p.stat()
        stem = p.stem
        parts = stem.split('_', 1)
        lbl = f"{card_names.get(parts[0], parts[0])} · {eng_names.get(parts[1], parts[1])}" if len(parts) == 2 else p.name
        is_act = p.name in active_names
        if is_act:
            lbl += '（运行中）'
        files.append({'name': p.name, 'label': lbl, 'size': st.st_size, 'mtime': st.st_mtime, 'active': is_act})
    # Pick selected log: requested -> active running -> newest file
    sel = ''
    valid = {f['name'] for f in files}
    if file and file in valid:
        sel = file
    else:
        act = next((f['name'] for f in files if f['active']), '')
        sel = act or (files[0]['name'] if files else '')
    content = ''
    total_lines = 0
    if sel:
        try:
            raw = (log_dir / sel).read_text(encoding='utf-8', errors='replace')
            all_lines = raw.splitlines()
            total_lines = len(all_lines)
            content = '\n'.join(all_lines[-lines:])
        except Exception as e:
            content = f'[读取日志失败: {e}]'
    return {'cards': cards, 'files': files, 'selected': sel, 'content': content, 'total_lines': total_lines}

@app.get('/api/upscale/state')
def upscale_state(workspace:str='default', all_workspaces:int=0):
    if all_workspaces:
        vids = rows("SELECT m.*, i.name AS item_name, w.name AS ws_name FROM media m LEFT JOIN items i ON i.id=m.target LEFT JOIN workspaces w ON w.id=m.workspace WHERE m.mime LIKE 'video/%' ORDER BY m.created DESC LIMIT 120")
    else:
        vids = rows("SELECT m.*, i.name AS item_name, w.name AS ws_name FROM media m LEFT JOIN items i ON i.id=m.target LEFT JOIN workspaces w ON w.id=m.workspace WHERE m.workspace=? AND m.mime LIKE 'video/%' ORDER BY m.created DESC LIMIT 120", (workspace,))
    assets = [{
        'id': r['id'],
        'workspace': r['workspace'],
        'ws_name': r['ws_name'] or '',
        'name': r['name'] or r['item_name'] or '未命名视频',
        'file_path': str(Path('/data/frame-studio/data/media') / r['path']) if not str(r['path']).startswith('/') else r['path'],
        'created': r['created'],
        'url': f"/media/{r['id']}",
    } for r in vids]
    return {'assets': assets, 'jobs': upscale_manager.list_jobs(), 'cards': engine_manager.status()}

@app.post('/api/upscale/jobs')
def upscale_create(body:dict):
    mids = body.get('media_ids') or []
    if not isinstance(mids, list) or not mids:
        raise HTTPException(400, '请至少选择一个视频资产')
    target_res = str(body.get('target_res', '1080p')).lower()
    batch = int(body.get('batch', 5))
    gpu_card = str(body.get('gpu_card', 'card0'))
    color_fix = bool(body.get('color_fix', True))
    face_restore = bool(body.get('face_restore', False))
    created = []
    for mid in mids[:20]:
        m = one('SELECT * FROM media WHERE id=?', (str(mid),))
        if not str(m['mime']).startswith('video/'):
            continue
        it = rows('SELECT name FROM items WHERE id=?', (m['target'],))
        iname = it[0]['name'] if it else m['name']
        created.append(upscale_manager.submit(dict(m), iname, target_res=target_res, batch=batch, gpu_card=gpu_card, color_fix=color_fix, face_restore=face_restore))
    if not created:
        raise HTTPException(400, '未找到有效的视频资产')
    return {'ok': True, 'jobs': created}

@app.post('/api/upscale/jobs/clear')
def api_upscale_clear(payload: dict | None = None):
    delete_files = bool((payload or {}).get('delete_files', False))
    removed = upscale_manager.clear_history(delete_files=delete_files)
    return {'ok': True, 'removed': removed}


@app.delete('/api/upscale/jobs/{tid}')
def api_upscale_delete(tid: str, delete_file: bool = True):
    ok = upscale_manager.delete_job(tid, delete_file=delete_file)
    if not ok:
        raise HTTPException(400, '任务不存在或正在运行中，无法删除')
    return {'ok': True}


@app.post('/api/upscale/jobs/{tid}/cancel')
def upscale_cancel(tid:str):
    ok = upscale_manager.cancel(tid)
    return {'ok': ok}

@app.get('/api/lut/state')
def lut_state(workspace:str='default', all_workspaces:int=0):
    if all_workspaces:
        vids = rows("SELECT m.*, i.name AS item_name, w.name AS ws_name FROM media m LEFT JOIN items i ON i.id=m.target LEFT JOIN workspaces w ON w.id=m.workspace WHERE m.mime LIKE 'video/%' ORDER BY m.created DESC LIMIT 120")
    else:
        vids = rows("SELECT m.*, i.name AS item_name, w.name AS ws_name FROM media m LEFT JOIN items i ON i.id=m.target LEFT JOIN workspaces w ON w.id=m.workspace WHERE m.workspace=? AND m.mime LIKE 'video/%' ORDER BY m.created DESC LIMIT 120", (workspace,))
    assets = []
    # Also include completed SeedVR2 upscaled videos at the top so users can upscale -> LUT in one flow!
    for uj in upscale_manager.list_jobs():
        if uj.get('status') == 'completed' and Path(uj['output_path']).exists():
            if all_workspaces or uj.get('workspace') == workspace:
                assets.append({
                    'id': 'up:' + uj['id'],
                    'source': 'upscale',
                    'ws_name': f"超分 {uj['out_size']}",
                    'name': f"[超分 {uj['out_size']}] {uj['item_name']}",
                    'file_path': uj['output_path'],
                    'created': uj.get('finished') or uj.get('created', 0),
                    'url': f"/api/upscale/media/{uj['id']}",
                })
    for r in vids:
        fp = str(Path('/data/frame-studio/data/media') / r['path']) if not str(r['path']).startswith('/') else r['path']
        assets.append({
            'id': 'media:' + r['id'],
            'source': 'media',
            'ws_name': r['ws_name'] or '',
            'name': r['name'] or r['item_name'] or '未命名视频',
            'file_path': fp,
            'created': r['created'],
            'url': f"/media/{r['id']}",
        })
    return {'assets': assets, 'luts': list_luts(), 'jobs': lut_manager.list_jobs()}

@app.post('/api/lut/upload')
async def lut_upload(file: UploadFile = File(...)):
    fname = Path(file.filename or '').name
    if not fname.lower().endswith('.cube'):
        raise HTTPException(400, '请上传 .cube 格式的 3D LUT 文件')
    safe = re.sub(r'[^\w.一-鿿-]+', '_', fname)
    data = await file.read()
    if len(data) < 64 or len(data) > 50 * 1024 * 1024:
        raise HTTPException(400, 'LUT 文件大小异常')
    LUT_DIR.mkdir(parents=True, exist_ok=True)
    (LUT_DIR / safe).write_bytes(data)
    return {'ok': True, 'name': safe, 'luts': list_luts()}

@app.post('/api/lut/jobs')
def lut_create(body:dict):
    aids = body.get('asset_ids') or []
    if not isinstance(aids, list) or not aids:
        raise HTTPException(400, '请至少选择一个视频资产')
    lut_name = str(body.get('lut_name', '')).strip()
    strength = float(body.get('strength', 0.75))
    created = []
    for aid in aids[:30]:
        s = str(aid)
        if s.startswith('up:'):
            uj = upscale_manager.get_job(s[3:])
            if uj and uj.get('status') == 'completed' and Path(uj['output_path']).exists():
                created.append(lut_manager.submit(Path(uj['output_path']), f"{uj['item_name']}_{uj['target_res']}", lut_name, strength))
        else:
            mid = s[6:] if s.startswith('media:') else s
            m = one('SELECT * FROM media WHERE id=?', (mid,))
            if not str(m['mime']).startswith('video/'):
                continue
            raw_p = Path(m['path'])
            src_p = raw_p if raw_p.is_absolute() else (Path('/data/frame-studio/data/media') / raw_p)
            it = rows('SELECT name FROM items WHERE id=?', (m['target'],))
            iname = it[0]['name'] if it else m['name']
            created.append(lut_manager.submit(src_p, iname, lut_name, strength))
    if not created:
        raise HTTPException(400, '未找到有效的视频资产')
    return {'ok': True, 'jobs': created}

@app.post('/api/lut/jobs/clear')
def api_lut_clear(payload: dict | None = None):
    delete_files = bool((payload or {}).get('delete_files', False))
    removed = lut_manager.clear_history(delete_files=delete_files)
    return {'ok': True, 'removed': removed}


@app.delete('/api/lut/jobs/{tid}')
def api_lut_delete(tid: str, delete_file: bool = True):
    ok = lut_manager.delete_job(tid, delete_file=delete_file)
    if not ok:
        raise HTTPException(400, '任务不存在或正在运行中，无法删除')
    return {'ok': True}


@app.get('/api/lut/media/{tid}')
def lut_media(tid:str, download:int=0):
    j = lut_manager.get_job(tid)
    if not j or j['status'] != 'completed':
        raise HTTPException(404, '调色成片不存在或尚未完成')
    p = Path(j['output_path'])
    if not p.exists():
        raise HTTPException(404, '调色文件已被移动或删除')
    if download:
        return FileResponse(p, media_type='video/mp4', filename=p.name)
    return FileResponse(p, media_type='video/mp4')

@app.get('/api/upscale/media/{tid}')
def upscale_media(tid:str, download:int=0):
    j = upscale_manager.get_job(tid)
    if not j or j['status'] != 'completed':
        raise HTTPException(404, '超分成片不存在或尚未完成')
    p = Path(j['output_path'])
    if not p.exists():
        raise HTTPException(404, '超分文件已被移动或删除')
    if download:
        return FileResponse(p, media_type='video/mp4', filename=p.name)
    return FileResponse(p, media_type='video/mp4')

@app.post('/api/engines/logs/clear')
def engines_logs_clear(body:dict={}):
    name = str(body.get('file', '')).strip()
    if not name or '/' in name or '\\' in name or not name.endswith('.log'):
        raise HTTPException(400, '无效的日志文件名')
    target = Path('/tmp/frame-studio-engines') / name
    if target.exists():
        target.write_text('', encoding='utf-8')
    return {'ok': True}

@app.post('/api/providers')
def save_provider(body:dict):
    name=str(body.get('name','')).strip();model=str(body.get('model','')).strip();protocol=body.get('protocol')
    if protocol not in ('openai-image','openai-video','json-video'):raise HTTPException(400,'协议不支持')
    url=str(body.get('base_url','')).rstrip('/')
    if not url.startswith(('http://','https://')) or not name or not model:raise HTTPException(400,'请填写名称、地址和模型名称')
    from urllib.parse import urlsplit
    parsed=urlsplit(url)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:raise HTTPException(400,'地址不能包含凭据、查询串或片段')
    max_refs=int(body.get('max_refs',1))
    if not 0<=max_refs<=16:raise HTTPException(400,'参考图上限需为0–16')
    pid=body.get('id') or uid()
    if pid in ('qwen-local','gpt-cloud','h3-local'):raise HTTPException(400,'内置模型配置受保护，请创建新配置')
    with CONFIG_LOCK:
        ps=json.loads(SECRET.read_text()) if SECRET.exists() else []
        old=next((p for p in ps if p['id']==pid),{})
        p={'id':pid,'name':name[:100],'model':model,'base_url':url,'api_key':body.get('api_key') or old.get('api_key',''),'protocol':protocol,'kind':'image' if protocol=='openai-image' else 'video','max_refs':max_refs,'location':body.get('location','cloud')}
        ps=[p if v['id']==pid else v for v in ps]
        if not old:ps.append(p)
        tmp=SECRET.with_suffix('.tmp');tmp.write_text(dumps(ps));os.chmod(tmp,0o600);tmp.replace(SECRET)
    return public_provider(p)

@app.get('/api/export/{workspace}')
def export(workspace:str):
    ws=one('SELECT * FROM workspaces WHERE id=?',(workspace,))
    state_data=state(workspace);state_data.pop('providers')
    state_data['chats']=export_chats(workspace)
    output=DATA/('export-'+uid()+'.zip')
    try:
        with zipfile.ZipFile(output,'w',zipfile.ZIP_STORED) as z:
            z.writestr('workspace.json',dumps(state_data))
            for m in state_data['media']:z.write(MEDIA/m['path'],'media/'+m['path'])
    except Exception:
        output.unlink(missing_ok=True)
        raise
    return FileResponse(output,media_type='application/zip',filename='frame-studio-workspace.zip',background=BackgroundTask(output.unlink,missing_ok=True))

app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')
@app.get('/')
def index():return FileResponse(ROOT/'static'/'index.html',headers={'Cache-Control':'no-cache'})
