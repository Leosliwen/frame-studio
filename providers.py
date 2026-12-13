"""Explicit media adapters. Prompts are never rewritten or concatenated.

Local Qwen-Image-2.1-Turbo (:8098, Card 0) and MiniMax-H3 (:8097, Card 1) connect
directly to native GaudiInfer servers (g2e_qwen21_server / g2e_h3_server).
"""
from __future__ import annotations
import base64
import io
import json
import math
import os
from pathlib import Path
import time

import httpx
from PIL import Image

from engine_manager import manager as engine_manager

COMFY=os.environ.get('STUDIO_COMFY_URL','http://127.0.0.1:8188').rstrip('/')
QWEN=os.environ.get('STUDIO_QWEN_URL','http://127.0.0.1:8098/v1').rstrip('/')
H3=os.environ.get('STUDIO_H3_URL','http://127.0.0.1:8097/v1').rstrip('/')
CANVASES={'1088p':(1920,1088),'928p':(1664,928),'768p':(1344,768),'640p':(1152,640),'576p':(1024,576),'544p':(960,544),'480p':(832,480),'384p':(640,384)}
ACTIVE={'queued','pending','processing','running','in_progress','submitted'}

def client(timeout=1900):
    return httpx.Client(timeout=httpx.Timeout(timeout,connect=30),follow_redirects=True,trust_env=False,transport=httpx.HTTPTransport(retries=2))

def checked(response):
    if response.is_error:
        try:
            error=response.json(); error=error.get('error',error.get('detail',error))
            if isinstance(error,dict):error=error.get('message',error)
            msg=json.dumps(error,ensure_ascii=False) if not isinstance(error,str) else error
        except Exception:msg=response.text[:1000]
        raise ValueError(f'模型接口返回 {response.status_code}：{msg[:1200]}')
    return response

def data_url(ref):
    return 'data:'+ref['mime']+';base64,'+base64.b64encode(Path(ref['file']).read_bytes()).decode()

def dimensions(settings,video=False):
    ratio=settings.get('ratio','16:9' if video else '1:1')
    if ratio not in ('1:1','16:9','9:16','4:3','3:4','3:2','2:3','21:9'):raise ValueError('比例不支持')
    a,b=map(int,ratio.split(':'))
    if video:
        res=settings.get('resolution','768p')
        if res not in CANVASES:raise ValueError('视频分辨率不支持')
        w,h=CANVASES[res]
        if ratio=='16:9':return w,h
        if ratio=='9:16':return h,w
        return (max(256,int(h*a/b/32)*32),h) if a>=b else (h,max(256,int(h*b/a/32)*32))
    edge=int(settings.get('image_edge',1024))
    if edge not in (1024,1536,2048):raise ValueError('图片尺寸不支持')
    return (edge,max(256,round(edge*b/a/32)*32)) if a>=b else (max(256,round(edge*a/b/32)*32),edge)

def effective_mode(refs,settings):
    if any(isinstance(r,dict) and r.get('mime','').startswith(('video/','audio/')) for r in (refs or [])):
        return 'reference'
    mode=settings.get('mode','auto')
    if mode=='auto':
        return 'reference' if refs else 'text'
    return mode

def validate_generation(p,refs,s):
    _img_n=sum(1 for r in refs if r.get('mime','').startswith('image/'))
    _vid_n=sum(1 for r in refs if r.get('mime','').startswith('video/'))
    _aud_n=sum(1 for r in refs if r.get('mime','').startswith('audio/'))
    if _img_n>p.get('max_refs',0):raise ValueError(f'所选模型最多支持 {p.get("max_refs",0)} 张参考图')
    if _vid_n>3:raise ValueError('单次最多支持 3 个参考视频')
    if _aud_n>3:raise ValueError('单次最多支持 3 个参考音频')
    if (_vid_n>0 or _aud_n>0) and p.get('protocol')!='comfy-h3':raise ValueError('当前仅本地 GaudiInfer H3 支持参考视频和参考音频')
    if not isinstance(s,dict):raise ValueError('生成参数格式不正确')
    if p.get('kind')=='video' and str(s.get('selflift_stage1_only') or '').strip().lower() in ('1','true','yes','on') and str(s.get('selflift') or '0').strip() not in ('1','2d','3d','lms','sharpness','true','True','on'):
        raise ValueError('「仅一采预览」需要先开启 SelfLift 防糊精修（如 LMS v0.1）')
    dimensions(s,p['kind']=='video')
    seed=s.get('seed',-1)
    if type(seed) is not int or not -1<=seed<=2147483647:raise ValueError('种子需为-1（随机）或0–2147483647整数')
    if p['kind']=='video':
        duration=float(s.get('duration',5))
        if not math.isfinite(duration) or not 1<=duration<=60:raise ValueError('视频时长需为1–60秒')
        mode=effective_mode(refs,s)
        if mode not in ('text','reference','first','last','first_last'):raise ValueError('视频模式不支持')
        if mode=='text' and refs:raise ValueError('纯文字模式不接受参考图，请移除参考图或切换模式')
        if mode=='reference' and not refs:raise ValueError('多图参考模式需要至少一张图片')
        if mode in ('first','last','first_last') and len(refs)!=(2 if mode=='first_last' else 1):raise ValueError('首帧/尾帧模式需要一张图，首尾帧模式需要两张图（按列表顺序）')
        if p['protocol']=='comfy-h3':
            if s.get('ratio','16:9') not in ('16:9','9:16','1:1','4:3','3:4','21:9'):raise ValueError('本地H3支持16:9、9:16、1:1、4:3、3:4和21:9比例')
            if not 3<=duration<=30:raise ValueError('本地H3单段支持3–30秒')
            if mode=='reference' and _img_n>9:raise ValueError('本地 GaudiInfer H3 (Ref2VA) 最多支持 9 张参考图')
        elif mode in ('last','first_last'):raise ValueError('此云端视频适配器未配置首尾帧协议，请使用本地H3或多图参考')
    elif p['protocol']=='qwen-local' and s.get('image_edge',1024)>2048:raise ValueError('本地图片边长不能超过2048')

def decode_images(result,http):
    output=[]
    for value in result.get('data',[]):
        if value.get('b64_json'):
            data=base64.b64decode(value['b64_json'])
        elif value.get('url'):
            # Signed media links never receive the model API credential.
            data=checked(http.get(value['url'])).content
        else:continue
        with Image.open(io.BytesIO(data)) as im:
            mime=Image.MIME.get(im.format,'image/png')
            if all(hi<=1 for lo,hi in im.convert('RGB').getextrema()):
                raise ValueError('模型返回全黑图片，已阻止记为成功；请检查模型与参考图配置')
        output.append((data,mime))
    if not output:raise ValueError('接口没有返回可保存的图片')
    return output

def generate_image(p,prompt,refs,s,report):
    validate_generation(p,refs,s)
    w,h=dimensions(s)
    local=p['protocol']=='qwen-local'
    if not local and p['model'].startswith('gpt-image-2') and w*h<1024*1024:
        scale=math.sqrt(1024*1024/(w*h))
        w=math.ceil(w*scale/32)*32;h=math.ceil(h*scale/32)*32
    payload={'model':p['model'],'prompt':prompt,'size':f'{w}x{h}','n':1}
    seed=s.get('seed',-1)
    if local and seed<0:seed=int.from_bytes(os.urandom(4),'little')%2147483648
    if seed>=0 and (local or not p['model'].startswith('gpt-image')):payload['seed']=seed
    if not local:payload['quality']=s.get('quality','medium')
    if local:
        card=s.get('gpu_card') or 'auto'
        base=engine_manager.ensure_engine('qwen-image',card,report=report)
        report(f'正在发送图片请求到 GaudiInfer Qwen-Image-2.1-Turbo（{base}），提示词保持原文')
    else:
        base=p['base_url'].rstrip('/')
        report('正在发送图片请求，提示词保持原文')
    with client() as http:
        headers={'Authorization':'Bearer '+p['api_key']} if p.get('api_key') and not local else {}
        if local:
            payload['response_format']='b64_json'
            if refs:
                files=[('image',(f'reference_{i+1}'+Path(r['file']).suffix,Path(r['file']).read_bytes(),r['mime'])) for i,r in enumerate(refs)]
                result=checked(http.post(base+'/images/edits',data={k:str(v) for k,v in payload.items()},files=files,headers=headers)).json()
            else:
                result=checked(http.post(base+'/images/generations',json=payload,headers=headers)).json()
        else:
            if refs:payload['images']=[{'image_url':data_url(r)} for r in refs]
            result=checked(http.post(base+('/images/edits' if refs else '/images/generations'),json=payload,headers=headers)).json()
        return decode_images(result,http)

def generate_h3_native(p,prompt,refs,s,report,set_upstream,jid):
    try:
        return _generate_h3_native_once(p,prompt,refs,s,report,set_upstream,jid)
    except Exception as exc:
        if 'plan alloc failed' in str(exc):
            card = 'card1' if any(r.get('mime','').startswith('video/') for r in refs) else (s.get('gpu_card') or ('card1' if p.get('id')=='h3-card0' else 'auto'))
            report('检测到显卡 SCAL 编译计划池已满（128 MiB），正在自动重启该卡引擎并重试…')
            if card in ('card0', 'card1'):
                engine_manager.stop_card(card)
            else:
                engine_manager.stop_all()
            return _generate_h3_native_once(p,prompt,refs,s,report,set_upstream,jid)
        raise


YZ_COMMUNITY_DIR='/nvme/models/MiniMax-H3-adapters/community/'
YZ_LORA_FILES={
    'dmad':YZ_COMMUNITY_DIR+'minimax_h3_dmad_full_dareties_v4_step600_comfy_fro.safetensors',
    'mystic':YZ_COMMUNITY_DIR+'MysticXXX_MMH3-V1.safetensors',
    'combat':YZ_COMMUNITY_DIR+'H3_Combat_V2.safetensors',
    'motion':YZ_COMMUNITY_DIR+'Motion_Repair_V2.safetensors',
    'fightflow':YZ_COMMUNITY_DIR+'H3_Fight_Flow_V1.safetensors',
}

def resolve_yz_lora_stack(s:dict)->list[dict]:
    lp=s.get('lora_preset') or 'quality'
    ls_raw=float(s.get('lora_scale') or 0)
    gscale=ls_raw if ls_raw>0 else 1.0
    def _opt_f(key, default):
        v=s.get(key)
        return float(v) if v not in (None,'') else default
    stack=[]
    dmad_w=_opt_f('lora_dmad_w', 0.80)
    if abs(dmad_w)>1e-5 and Path(YZ_LORA_FILES['dmad']).exists():
        stack.append({'path':YZ_LORA_FILES['dmad'],'scale':round(dmad_w*gscale,4)})
    mystic_en=str(s.get('mystic_enable') or 'auto').strip().lower()
    if mystic_en not in ('0','off','false','bypass'):
        def_mw=0.45 if lp=='yz_wu_m45' else 0.35
        mw=_opt_f('lora_mystic_w', def_mw)
        if abs(mw)>1e-5 and Path(YZ_LORA_FILES['mystic']).exists():
            stack.append({'path':YZ_LORA_FILES['mystic'],'scale':round(mw*gscale,4)})
    fight_en=str(s.get('fight_loras_enable') or 'auto').strip().lower()
    fight_on=(fight_en in ('1','on','true')) or (fight_en=='auto' and lp in ('yz_wu','yz_wu_m45'))
    if fight_on:
        for k,def_w in (('combat',0.65),('motion',0.35),('fightflow',0.35)):
            w=_opt_f(f'lora_{k}_w', def_w)
            if abs(w)>1e-5 and Path(YZ_LORA_FILES[k]).exists():
                stack.append({'path':YZ_LORA_FILES[k],'scale':round(w*gscale,4)})
    return stack

def _generate_h3_native_once(p,prompt,refs,s,report,set_upstream,jid):
    mode=effective_mode(refs,s);w,h=dimensions(s,True)
    seed=s.get('seed',-1)
    if seed<0:seed=int.from_bytes(os.urandom(4),'little')%2147483648
    duration=float(s.get('duration',5))
    is_ref=(mode=='reference')
    img_refs=[r for r in refs if r.get('mime','').startswith('image/')]
    vid_refs=[r for r in refs if r.get('mime','').startswith('video/')]
    aud_refs=[r for r in refs if r.get('mime','').startswith('audio/')]
    has_vid_refs=(len(vid_refs)>0)
    if has_vid_refs or len(aud_refs)>0:
        is_ref=True
    engine_kind='h3-ref2va' if is_ref else 'h3-fl2va'
    sl_mode=str(s.get('selflift') or '0').strip()
    use_selflift=sl_mode in ('1','2d','3d','lms','sharpness','true','True','on')
    stage1_only=str(s.get('selflift_stage1_only') or '').strip().lower() in ('1','true','yes','on')
    if stage1_only and not use_selflift:
        raise ValueError('「仅一采预览」需要先开启 SelfLift 防糊精修（如 LMS v0.1）')
    if has_vid_refs:
        engine_manager.stop_card('card0')
        card='card1'
        report('检测到参考视频，已预留卡0运行 HPU 视频参考编码，H3 主引擎调度至卡1')
    else:
        card=s.get('gpu_card') or ('card1' if p.get('id')=='h3-card0' else 'auto')
    h3_base=engine_manager.ensure_engine(engine_kind,card,report=report)
    fields=[
        ('prompt',(None,prompt)),
        ('size',(None,f'{w}x{h}')),
        ('duration',(None,str(duration))),
        ('seed',(None,str(seed))),
    ]
    lora_preset=s.get('lora_preset') or 'quality'
    is_base=(lora_preset=='none')
    step_preset=s.get('step_preset') or 'auto'
    custom_steps=int(s.get('steps') or 0)
    if custom_steps>0:
        steps_val=max(1,min(custom_steps,60))
    elif is_base:
        steps_val=20
    elif is_ref:
        steps_val=4
    elif step_preset=='4_3_1':
        steps_val=4
    elif step_preset=='8_5_3':
        steps_val=8
    else:
        steps_val=4 if is_ref else 8
    # Guardrail: Ref2VA with 4-step Turbo LoRA stays at 4 steps unless user explicitly picks base (none) or custom steps
    if is_ref and not is_base and custom_steps<=0:
        steps_val=4
    is_yz=(lora_preset in ('yz_wu','yz_wu_m45','yz_wen'))
    is_fight_preset=(lora_preset in ('yz_wu','yz_wu_m45'))
    if is_yz and custom_steps<=0:
        steps_val=12

    custom_seq=s.get('sequential_steps')
    if custom_seq is not None and str(custom_seq).strip()!='' and int(custom_seq)>=0:
        seq_val=int(custom_seq)
    elif steps_val==4:
        seq_val=3
    elif steps_val==6:
        seq_val=4
    elif steps_val==8:
        seq_val=5
    else:
        seq_val=-1  # let C++ engine auto-compute (~2/3 sequential)

    # Video & audio flow shift (base model & Ref2V Turbo default 12.0; FL2V Turbo default 6.0)
    fs_raw=float(s.get('flow_shift') or 0)
    flow_shift=fs_raw if fs_raw>0 else (12.0 if (is_base or is_ref or is_yz) else 6.0)
    afs_raw=float(s.get('audio_flow_shift') or 0)
    audio_flow_shift=afs_raw if afs_raw>0 else 3.0

    fields.append(('steps',(None,str(steps_val))))
    fields.append(('sequential_steps',(None,str(seq_val))))
    fields.append(('flow_shift',(None,str(flow_shift))))
    fields.append(('audio_flow_shift',(None,str(audio_flow_shift))))

    # Optional ComfyUI sliding-window & LoRA scale overrides
    ls_raw=float(s.get('lora_scale') or 0)
    if ls_raw>0 and abs(ls_raw-1.0)>1e-4:
        fields.append(('lora_scale',(None,str(ls_raw))))
    wf_raw=int(s.get('window_frames') or 0)
    if wf_raw>0:
        fields.append(('window_frames',(None,str(wf_raw))))
    wo_raw=int(s.get('window_overlap') or 0)
    if wo_raw>0:
        fields.append(('window_overlap',(None,str(wo_raw))))
    cf_raw=int(s.get('carry_frames') or 0)
    if cf_raw>0:
        fields.append(('carry_frames',(None,str(cf_raw))))
    sig_sched=str(s.get('sigma_schedule') or '').strip()
    if sig_sched=='auto':
        sig_sched=''
    if not sig_sched:
        if lora_preset in ('yz_wu','yz_wu_m45'):
            sig_sched='beta'
        elif lora_preset=='yz_wen':
            sig_sched='linear'
    if sig_sched:
        fields.append(('sigma_schedule',(None,sig_sched)))
    # Runtime motion_speed_slider_mmh3_v1.1 (-10..+10; YZ Wu default +1.0)
    _ss_raw=s.get('speed_slider')
    speed_slider=float(_ss_raw) if _ss_raw not in (None,'') else (1.0 if lora_preset in ('yz_wu','yz_wu_m45') else 0.0)
    if abs(speed_slider)>1e-5:
        fields.append(('speed_slider',(None,str(speed_slider))))
    if s.get('ref_video_include_audio') in (False,'0','false','off'):
        fields.append(('ref_video_include_audio',(None,'0')))
    if use_selflift:
        sl_arch=sl_mode if sl_mode in ('2d','3d','lms','sharpness') else ('lms' if is_yz else '2d')
        def_trans=6
        no_sigma_refine=(sig_sched=='beta' or is_yz)
        def_extra=0 if no_sigma_refine else 1
        def_lscale=0.60 if is_yz else 0.50
        fields.append(('selflift',(None,'1')))
        fields.append(('selflift_arch',(None,sl_arch)))
        fields.append(('selflift_transition',(None,str(int(s.get('selflift_transition') or def_trans)))))
        fields.append(('selflift_lowres_scale',(None,str(float(s.get('selflift_lowres_scale') or def_lscale)))))
        refine_extra=0 if no_sigma_refine else int(s.get('sigma_refine_extra') if s.get('sigma_refine_extra') not in (None,'') else def_extra)
        fields.append(('sigma_refine_extra',(None,str(refine_extra))))
        fields.append(('sigma_refine_start',(None,str(float(s.get('sigma_refine_start') or 0.7)))))
        if stage1_only:
            s1_dir=Path('/nvme/frame-studio-stage1-cache')
            s1_dir.mkdir(parents=True,exist_ok=True)
            s1_cache=str(s1_dir/f'{jid}.g2s1')
            fields.append(('selflift_stage1_only',(None,'1')))
            fields.append(('stage1_cache_path',(None,s1_cache)))

    # SelfLiftAvatarH3TST (anti motion-smear temporal query temperature) + dense attention (no block-sparse)
    _tst_raw=s.get('tst_tau')
    tst_tau=float(_tst_raw) if _tst_raw not in (None,'') else (0.2 if lora_preset in ('yz_wu','yz_wu_m45') else 0.0)
    if tst_tau>0:
        fields.append(('tst_tau',(None,str(tst_tau))))
    _da_raw=s.get('dense_attn')
    dense_attn=(str(_da_raw).strip() in ('1','true','True','on')) if _da_raw not in (None,'') else is_fight_preset
    if dense_attn:
        fields.append(('dense_attn',(None,'1')))
    merged_dir='/nvme/models/MiniMax-H3-adapters/merged/'
    l2v_dir='/nvme/models/MiniMax-H3-adapters/LightX2V/'
    if is_base:
        fields.append(('lora_path',(None,'none')))
    elif is_yz:
        yz_stack=resolve_yz_lora_stack(s)
        if yz_stack:
            fields.append(('loras',(None,json.dumps(yz_stack,ensure_ascii=False))))
        else:
            fields.append(('lora_path',(None,'none')))
    else:
        if is_ref:
            lora_map={
                'turbo':l2v_dir+'minimax_h3_ref2v_turbo_4step_v0.1_bf16.safetensors',
                'quality':merged_dir+'ref2v_turbo4_quality.safetensors',
                'all4':merged_dir+'ref2v_turbo4_all4.safetensors',
            }
        elif steps_val<=4:
            lora_map={
                'turbo':l2v_dir+'minimax_h3_fl2v_turbo_4step_v1.0_768p_bf16.safetensors',
                'quality':merged_dir+'fl2v_turbo4_quality.safetensors',
                'all4':merged_dir+'fl2v_turbo4_all4.safetensors',
            }
        else:
            lora_map={
                'turbo':l2v_dir+'minimax_h3_fl2v_turbo_8step_v1.2_768p_bf16.safetensors',
                'quality':merged_dir+'fl2v_turbo8_quality.safetensors',
                'all4':merged_dir+'fl2v_turbo8_all4.safetensors',
            }
        lora_map['yz_wu']=merged_dir+'yz_ultimate_wu.safetensors'
        lora_map['yz_wu_m45']=merged_dir+'yz_ultimate_wu_m45.safetensors'  # A/B: MysticXXX 0.45 (author video)
        lora_map['yz_wen']=merged_dir+'yz_ultimate_wen.safetensors'
        lora_path=lora_map.get(lora_preset)
        if not lora_path:
            raise ValueError(f'LoRA 预设 {lora_preset} 已归档移除，请在下拉框中重新选择当前可用的 LoRA 增强预设')
        if Path(lora_path).exists():
            fields.append(('lora_path',(None,lora_path)))
    files=[]
    if is_ref:
        fields.append(('mode',(None,'ref2va')))
        for i,r in enumerate(img_refs[:9]):
            files.append(('ref_images',(f'ref_img_{i+1}{Path(r["file"]).suffix}',Path(r['file']).read_bytes(),r['mime'])))
        for i,r in enumerate(vid_refs[:3]):
            files.append(('ref_videos',(f'ref_vid_{i+1}{Path(r["file"]).suffix}',Path(r['file']).read_bytes(),r['mime'])))
        for i,r in enumerate(aud_refs[:3]):
            files.append(('ref_audios',(f'ref_aud_{i+1}{Path(r["file"]).suffix}',Path(r['file']).read_bytes(),r['mime'])))
    elif refs:
        if mode=='last':
            fields.append(('frame_indices',(None,'[-1]')))
            r=refs[0]
            files.append(('input_reference',(f'last{Path(r["file"]).suffix}',Path(r['file']).read_bytes(),r['mime'])))
        elif len(refs)==1:
            fields.append(('frame_indices',(None,'[0]')))
            r=refs[0]
            files.append(('input_reference',(f'first{Path(r["file"]).suffix}',Path(r['file']).read_bytes(),r['mime'])))
        else:
            fields.append(('frame_indices',(None,'[0, -1]')))
            for i,r in enumerate(refs[:2]):
                files.append(('input_references',(f'frame_{i}{Path(r["file"]).suffix}',Path(r['file']).read_bytes(),r['mime'])))
    with client() as http:
        report(f'正在提交任务到本地 GaudiInfer {engine_kind}（{h3_base}）')
        result=checked(http.post(h3_base+'/videos',files=fields+files)).json()
        job_id=result.get('id')
        if not job_id:raise ValueError('本地 GaudiInfer H3 未返回任务ID：'+json.dumps(result,ensure_ascii=False)[:600])
        up_base={'h3_job_id':str(job_id),'actual_seed':seed,'engine':engine_kind,'card':card,'base_url':h3_base}
        set_upstream(up_base)
        deadline=time.monotonic()+14400
        while True:
            state=str(result.get('status','')).lower()
            if state in ('failed','cancelled','canceled','error'):
                raise ValueError('本地 GaudiInfer H3 生成失败：'+json.dumps(result.get('error',state),ensure_ascii=False)[:1200])
            if state in ('completed','succeeded','success','done'):
                up_done={**up_base,'width':result.get('width',w),'height':result.get('height',h),'target_width':result.get('target_width',w),'target_height':result.get('target_height',h),'stage1_only':bool(result.get('stage1_only',False)),'stage1_cache_path':result.get('stage1_cache_path',''),'timing':result.get('timing',{})}
                set_upstream(up_done)
                report('一采预览解码完成，正在保存预览视频' if up_done['stage1_only'] else 'H3 生成完成，正在保存视频到工作空间')
                return checked(http.get(h3_base+'/videos/'+str(job_id)+'/content',timeout=1200)).content
            if time.monotonic()>deadline:
                raise TimeoutError('本地 GaudiInfer H3 任务等待超过4小时')
            report('GaudiInfer H3 渲染中：'+(state or 'processing'))
            time.sleep(2)
            result=checked(http.get(h3_base+'/videos/'+str(job_id),timeout=60)).json()


def resume_h3_stage2(p,resume_meta,report,set_upstream,jid):
    try:
        return _resume_h3_stage2_once(p,resume_meta,report,set_upstream,jid)
    except Exception as exc:
        if 'plan alloc failed' in str(exc):
            card=resume_meta.get('card') or 'auto'
            report('检测到显卡 SCAL 编译计划池已满（128 MiB），正在自动重启该卡引擎并重试二采接力…')
            if card in ('card0','card1'):
                engine_manager.stop_card(card)
            else:
                engine_manager.stop_all()
            return _resume_h3_stage2_once(p,resume_meta,report,set_upstream,jid)
        raise

def _resume_h3_stage2_once(p,resume_meta,report,set_upstream,jid):
    cache_path=str(resume_meta.get('stage1_cache') or '').strip()
    if not cache_path or not Path(cache_path).is_file():
        raise ValueError('一采缓存文件不存在或已被清理，请重新生成一采预览')
    engine_kind=resume_meta.get('engine') or 'h3-ref2va'
    seed=resume_meta.get('seed',-1)
    card=resume_meta.get('card') or 'auto'
    report(f'原生 C++ HPU 上采样器单卡运行，正在 {card} 接力二采精修')
    h3_base=engine_manager.ensure_engine(engine_kind,card,report=report)
    fields=[('stage1_resume_path',(None,cache_path))]
    with client() as http:
        report(f'正在提交二采接力任务到本地 GaudiInfer {engine_kind}（跳过一采）')
        result=checked(http.post(h3_base+'/videos',files=fields)).json()
        job_id=result.get('id')
        if not job_id:raise ValueError('本地 GaudiInfer H3 未返回二采任务ID：'+json.dumps(result,ensure_ascii=False)[:600])
        up_base={'h3_job_id':str(job_id),'actual_seed':seed,'engine':engine_kind,'card':card,'base_url':h3_base,'resumed_from_media':resume_meta.get('source_media_id',''),'stage1_cache_path':cache_path}
        set_upstream(up_base)
        deadline=time.monotonic()+14400
        while True:
            state=str(result.get('status','')).lower()
            if state in ('failed','cancelled','canceled','error'):
                raise ValueError('本地 GaudiInfer H3 二采精修失败：'+json.dumps(result.get('error',state),ensure_ascii=False)[:1200])
            if state in ('completed','succeeded','success','done'):
                up_done={**up_base,'width':result.get('width',0),'height':result.get('height',0),'target_width':result.get('target_width',0),'target_height':result.get('target_height',0),'stage1_only':False,'timing':result.get('timing',{})}
                set_upstream(up_done)
                report('二采精修完成，正在保存高清成片到工作空间')
                return checked(http.get(h3_base+'/videos/'+str(job_id)+'/content',timeout=1200)).content
            if time.monotonic()>deadline:
                raise TimeoutError('本地 GaudiInfer H3 二采任务等待超过4小时')
            report('GaudiInfer H3 二采精修中（LMS 放大 + Stage 2）：'+(state or 'processing'))
            time.sleep(2)
            result=checked(http.get(h3_base+'/videos/'+str(job_id),timeout=60)).json()

def find_video_url(value):
    if isinstance(value,str):
        return value if value.startswith(('https://','http://')) else None
    if isinstance(value,list):
        for v in value:
            result=find_video_url(v)
            if result:return result
    if isinstance(value,dict):
        for key in ('video_url','url','output','outputs','video','videos','data','result'):
            if key in value:
                result=find_video_url(value[key])
                if result:return result
    return None

def cloud_video(p,prompt,refs,s,report,set_upstream):
    base=p['base_url'].rstrip('/');headers={'Authorization':'Bearer '+p['api_key']} if p.get('api_key') else {}
    w,h=dimensions(s,True)
    with client() as http:
        report('正在提交云端视频请求，提示词保持原文')
        if p['protocol']=='openai-video':
            payload={'model':p['model'],'prompt':prompt,'seconds':str(int(s.get('duration',5))),'size':f'{w}x{h}'}
            files=[('input_reference',(f'reference_{i+1}'+Path(r['file']).suffix,Path(r['file']).read_bytes(),r['mime'])) for i,r in enumerate(refs)]
            fields=[(key,(None,value)) for key,value in payload.items()]
            response=checked(http.post(base+'/videos',files=fields+files,headers=headers))
        else:
            payload={'model':p['model'],'prompt':prompt,'duration':s.get('duration',5),'aspect_ratio':s.get('ratio','16:9'),'resolution':s.get('resolution','768p')}
            if refs:payload['images']=[{'image_url':data_url(r)} for r in refs]
            if s.get('seed',-1)>=0:payload['seed']=s['seed']
            response=checked(http.post(base+'/videos',json=payload,headers=headers))
        if response.headers.get('content-type','').startswith('video/'):return response.content
        result=response.json()
        if isinstance(result.get('data'),dict):result=result['data']
        job_id=result.get('id') or result.get('task_id')
        if job_id:set_upstream({'cloud_job_id':str(job_id),'provider':p['id']})
        deadline=time.monotonic()+14400
        while True:
            state=str(result.get('status','')).lower()
            if state in ('failed','cancelled','canceled','error'):raise ValueError('云端视频生成失败：'+json.dumps(result.get('error',result.get('message',state)),ensure_ascii=False)[:1200])
            url=find_video_url(result)
            if url and state not in ACTIVE:
                return checked(http.get(url,timeout=1200)).content
            if state in ('completed','succeeded','success','done') and job_id:
                return checked(http.get(base+'/videos/'+str(job_id)+'/content',headers=headers,timeout=1200)).content
            if not job_id:raise ValueError('云端接口未返回视频URL或任务ID，请核对所选协议')
            if time.monotonic()>deadline:raise TimeoutError('云端任务等待超过4小时，请先在供应商处核对任务再重试')
            report('云端视频处理中：'+(state or '等待结果'))
            time.sleep(5)
            result=checked(http.get(base+'/videos/'+str(job_id),headers=headers,timeout=60)).json()
            if isinstance(result.get('data'),dict):result=result['data']

def generate_video(p,prompt,refs,s,report,set_upstream,jid):
    validate_generation(p,refs,s)
    if p['protocol']=='comfy-h3':return generate_h3_native(p,prompt,refs,s,report,set_upstream,jid)
    return cloud_video(p,prompt,refs,s,report,set_upstream)

def _health_url(base_v1):
    return base_v1[:-3]+'/health' if base_v1.endswith('/v1') else base_v1+'/health'

def provider_health(providers):
    cards_st=engine_manager.status()
    summary=' | '.join(f'{c["label"]}: {c["engine_label"]}' for c in cards_st)
    result=[]
    for p in providers:
        available=bool(p.get('api_key')) if p.get('location')=='cloud' else True
        message='已配置凭据；生成时连接云端' if available and p.get('location')=='cloud' else '已配置'
        if p['protocol'] in ('comfy-h3','qwen-local'):
            available=True
            message=f'按需自动启停就绪（{summary}）'
        result.append({'id':p['id'],'available':available,'message':message})
    return result
