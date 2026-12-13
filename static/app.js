'use strict';
const $=(q,root=document)=>root.querySelector(q);
const $$=(q,root=document)=>[...root.querySelectorAll(q)];
const escapeHTML=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const E=escapeHTML;
const labels={shot:'分镜',assistant:'AI 助手',character:'角色',scene:'场景',prop:'道具',tail:'尾帧',upscale:'视频超分',lut:'LUT 调色',history:'生成记录',logs:'显卡日志',settings:'模型设置',upload:'上传图片'};
const descriptions={shot:'自己写分镜，让每一帧都按你的想法发生。',character:'保存角色形象，在后续分镜中反复引用。',scene:'搭建故事发生的地方，保持画面环境一致。',prop:'记录关键物件，为镜头添加准确的视觉参考。',tail:'每段视频的最后一帧，都是下一段的起点。',upscale:'使用本地 Gaudi2 SeedVR2-3B C++ 引擎，将生成的 576p / 768p 视频无损超分至 1080p / 2K / 4K。',lut:'套用微单/电影胶片 3D LUT（.cube）去 AI 味，CPU 秒级处理不占显存，支持原片与超分成片批量调色。',history:'原始提示词、参考图、参数和每一次生成结果。',logs:'实时查看卡 0 / 卡 1 生图（Qwen-Image）与生视频（MiniMax-H3）推理引擎日志。',settings:'自由选择本地和云端模型，按需连接你的服务。'};
const statusLabels={queued:'排队中',running:'生成中',completed:'已完成',completed_warning:'已完成 · 有提示',failed:'生成失败',interrupted:'已中断',cancelled:'已取消'};
descriptions.assistant='直接与 GPT 聊天，讨论创意、打磨提示词，或继续任何想聊的话题。';
let state={workspaces:[],items:[],media:[],jobs:[],providers:[]};
const routeParams=new URLSearchParams(location.search);
let workspace=routeParams.get('workspace')||localStorage.getItem('fs-workspace')||'default';
let view=routeParams.get('view')||localStorage.getItem('fs-view')||'shot';
if(!labels[view])view='shot';
let draft=null,draftVersion=0,savedVersion=0,selectionDirty=false,saveTimer=null,saveChain=Promise.resolve(),search='',referenceSelection=[],createMode='',duplicateSourceId='',deleteId='',deleteKind='item',providerEdit='',loading=false,toastTimer;
const media=id=>state.media.find(m=>m.id===id);
const provider=id=>state.providers.find(p=>p.id===id);
const itemJobs=id=>state.jobs.filter(j=>j.target===id);
const activeJob=id=>itemJobs(id).find(j=>['queued','running'].includes(j.status));
const date=t=>new Date(t*1000).toLocaleString('zh-CN',{hour12:false,month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'});
const badge=j=>j?`<span class="badge ${['queued','running'].includes(j.status)?'running':j.status==='failed'?'failed':''}">${E(statusLabels[j.status]||j.status)}</span>`:'';

async function api(path,options={}){
  const headers=options.body instanceof FormData?{}:{'Content-Type':'application/json'};
  const response=await fetch(path,{...options,headers:{...headers,...options.headers},cache:'no-store'});
  if(!response.ok){let detail;try{detail=(await response.json()).detail}catch{detail='请求失败，请稍后再试'}throw new Error(typeof detail==='string'?detail:JSON.stringify(detail))}
  return response.json();
}
function toast(message,error=false){const el=$('#toast');el.textContent=message;el.classList.toggle('error',error);el.hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>el.hidden=true,error?7500:3200)}
function handleError(error){console.error(error);toast(error.message||'操作失败',true)}
function setConnection(ok){$('#connection').textContent=ok?'已连接':'连接中断';$('#connection').classList.toggle('offline',!ok)}

async function refresh(full=false){
  if(loading)return;loading=true;
  try{
    state=await api('/api/state?workspace='+encodeURIComponent(workspace));setConnection(true);
    if(state.workspace&&state.workspace!==workspace){workspace=state.workspace;localStorage.setItem('fs-workspace',workspace)}
    updateNavigation();
    if(full)render();
    else if(['shot','character','scene','prop'].includes(view)){renderList();updateOutputs()}
    else if(view==='history')updateHistory();
    else if(view==='tail')renderTail();
    else if(view==='assistant')Assistant.poll();
  }catch(error){setConnection(false);if(full)handleError(error)}
  finally{loading=false}
}
function updateNavigation(){
  const workspaceSignature=JSON.stringify(state.workspaces)+workspace;
  if($('#workspace').dataset.signature!==workspaceSignature){$('#workspace').dataset.signature=workspaceSignature;$('#workspace').innerHTML=state.workspaces.map(w=>`<option value="${w.id}" ${w.id===workspace?'selected':''}>${E(w.name)}</option>`).join('')}
  const delWsBtn=$('#delete-workspace');if(delWsBtn){const onlyOne=state.workspaces.length<=1;delWsBtn.disabled=onlyOne;delWsBtn.title=onlyOne?'至少保留一个工作空间':'删除当前工作空间及其所有资产'}
  $$('[data-count]').forEach(el=>el.textContent=el.dataset.count==='tail'?state.media.filter(m=>m.kind==='tail').length:state.items.filter(i=>i.kind===el.dataset.count).length);
  const activeCount=state.jobs.filter(j=>['queued','running'].includes(j.status)).length;
  $('#running-count').textContent=state.jobs.length;
  $('#running-count').title=`${state.jobs.length} 条记录，${activeCount} 个任务处理中`;
  $$('[data-view]').forEach(el=>el.classList.toggle('active',el.dataset.view===view));
  $('#breadcrumb').textContent=labels[view];$('#export').href='/api/export/'+workspace;
}
function heading(action=''){return `<div class="page-heading"><div><h1>${labels[view]}</h1><p>${descriptions[view]}</p></div><div class="page-heading-actions">${action}</div></div>`}
function empty(title,text,action=''){return `<div class="empty-panel"><div class="empty-visual" aria-hidden="true"><div></div><div>＋</div></div><h2>${title}</h2><p>${text}</p>${action}</div>`}
function newButton(){return `<button class="primary" data-action="create">＋ 新建${labels[view]}</button>`}
function render(){
  if(view==='assistant'){Assistant.render();return}
  if(view==='settings'){renderSettings();return}
  if(view==='history'){$('#content').innerHTML=heading('<button class="secondary" data-action="clear-history-records">仅清记录</button><button class="danger" data-action="clear-history-all">清除记录与文件</button>')+'<div id="history-list" class="history-list"></div>';updateHistory();return}
  if(view==='logs'){renderLogs();return}
  if(view==='upscale'){renderUpscale();return}
  if(view==='lut'){renderLut();return}
  if(view==='tail'){$('#content').innerHTML=heading()+'<div id="tail-gallery"></div>';renderTail();return}
  const items=state.items.filter(i=>i.kind===view);
  if(!draft||draft.kind!==view||!state.items.some(i=>i.id===draft.id)){draft=items[0]?structuredClone(items[0]):null;draftVersion=0;savedVersion=0;selectionDirty=false}
  $('#content').innerHTML=heading(newButton())+(items.length?`<div class="studio-layout"><div class="list-panel"><div class="list-toolbar"><input id="item-search" type="search" placeholder="搜索${labels[view]}" aria-label="搜索${labels[view]}" value="${E(search)}"></div><div id="item-list" class="item-list"></div></div><div id="editor-container"></div></div>`:empty(`从第一个${labels[view]}开始`,view==='shot'?'写下你的提示词。可以只用文字生成视频，也可以从素材库添加多张参考图。':'填写你自己的提示词，选择本地或云端模型。也可以先上传已有图片。',newButton()));
  renderList();renderEditor();
}
function renderList(){
  const root=$('#item-list');if(!root)return;
  const items=state.items.filter(i=>i.kind===view&&i.name.toLowerCase().includes(search.toLowerCase()));
  const markup=items.length?items.map((item,index)=>{
    const display=item.id===draft?.id?draft:item;
    const selected=media(item.selected),tail=state.media.find(m=>m.source===selected?.id&&m.kind==='tail')||state.media.find(m=>m.target===item.id&&m.kind==='tail');
    const image=selected?.mime.startsWith('image/')?selected:tail;
    const runningJob=activeJob(item.id);
    const job=runningJob||itemJobs(item.id)[0];
    const hasOutput=Boolean(selected||state.media.some(m=>m.target===item.id&&m.kind!=='tail'));
    const isRunning=Boolean(runningJob);
    const isDone=!isRunning&&(job?['completed','completed_warning'].includes(job.status):hasOutput);
    const statusIcon=isRunning
      ?`<span class="item-status-icon is-running" role="status" aria-label="${E(statusLabels[runningJob.status]||'生成中')}" title="${E(statusLabels[runningJob.status]||'正在生成…')}"></span>`
      :(isDone?`<span class="item-status-icon is-done" aria-label="已完成" title="已生成完成"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.4 8.4L6.6 11.6L12.7 4.7"/></svg></span>`:'');
    const cardCls=`item-card${draft?.id===item.id?' selected':''}${isRunning?' is-running':isDone?' is-done':''}`;
    const metaStatus=job?E(statusLabels[job.status]||job.status):(hasOutput?'已完成':'尚未生成');
    const cardBtn=`<button class="${cardCls}" data-action="select-item" data-id="${item.id}"><div class="item-thumb">${image?`<img src="${image.url}" alt="" loading="lazy">`:`<span class="number">${String(index+1).padStart(2,'0')}</span>`}</div><div class="item-info"><div class="item-name">${statusIcon}<span class="item-name-text">${E(display.name)}</span></div><div class="item-meta">${metaStatus}${display.refs.length?' · '+display.refs.length+' 张参考':''}</div></div></button>`;
    return view==='shot'?`<div class="item-card-wrap">${cardBtn}<button class="item-dup-btn" data-action="duplicate-item" data-id="${item.id}" title="一键复制此分镜（保留提示词、参考图与全部配置参数）">复制</button></div>`:cardBtn
  }).join(''):'<div class="small-empty">没有找到匹配的项目</div>';
  if(root._lastMarkup!==markup){root._lastMarkup=markup;root.innerHTML=markup}
}
function options(values,current){return values.map(([value,label])=>`<option value="${E(value)}" ${String(current)===String(value)?'selected':''}>${E(label)}</option>`).join('')}
function renderEditor(){
  const root=$('#editor-container');if(!root||!draft)return;
  const isVideo=draft.kind==='shot',s=draft.settings;
  root.innerHTML=`<article class="editor"><div class="editor-heading"><input id="item-name" aria-label="名称" maxlength="160" value="${E(draft.name)}"><span id="save-indicator" class="save-indicator">已保存</span>${isVideo?`<button class="secondary editor-dup-btn" data-action="duplicate-item" data-id="${draft.id}" title="复制当前分镜（保留提示词、参考图与全部配置参数）">复制分镜</button>`:''}<button class="icon-button" data-action="delete-item" title="删除${labels[view]}">×</button></div><div class="editor-body"><div class="editor-preview-column"><div id="preview-container"></div><div id="asset-views"></div></div><div class="editor-controls-column">${assetViewFields()}<div class="field-heading"><label for="prompt">${isVideo?'视频提示词':'图片提示词'}</label><small>完全由你控制</small></div><textarea id="prompt" class="prompt-field" spellcheck="false" placeholder="在这里填写你要发送给模型的完整提示词……">${E(draft.prompt)}</textarea><div class="prompt-note"><span class="status-dot"></span>${multiViewEnabled()?'多视角模式保留原始描述，并附加上方可查看的视角与一致性约束。':'保留你的原文、换行和空格，不自动润色或添加风格词。'}</div><div class="field-heading"><h3>参考图 <small id="reference-count"></small></h3><button class="text-link" data-action="open-references">从素材库选择 / 上传</button></div><div id="reference-strip" class="reference-strip"></div><div class="generation-settings"><label>生成模型<select id="model">${state.providers.filter(p=>p.kind===(isVideo?'video':'image')).map(p=>`<option value="${p.id}" ${draft.provider===p.id?'selected':''}>${E(p.name)}</option>`).join('')}</select></label><label>画面比例<select id="ratio">${options(['16:9','9:16','1:1','4:3','3:4','3:2','2:3','21:9'].map(x=>[x,x]),s.ratio||(isVideo?'16:9':multiViewEnabled()&&draft.kind==='character'?'3:4':'1:1'))}</select></label>${isVideo?`<label>生成方式<select id="mode">${options([['auto','自动 · 有图即多图参考'],['text','纯文字生成'],['reference','多图参考生成'],['first','首帧生成'],['last','尾帧生成'],['first_last','首尾帧生成']],s.mode||'auto')}</select></label><label>分辨率<select id="resolution">${options([['1088p','1088p（1920×1088 / 9:16为1088×1920 · 原生 1080p / 2.0MP）'],['928p','928p（1664×928 / 9:16为928×1664 · h3-fight 原版）'],['768p','768p（1344×768 / 9:16为768×1344）'],['640p','640p（1152×640 / 9:16为640×1152）'],['576p','576p（1024×576 / 9:16为576×1024）'],['544p','544p（960×544 / 9:16为544×960）'],['480p','480p（832×480 / 9:16为480×832）'],['384p','384p（640×384 / 9:16为384×640）']],s.resolution||'768p')}</select></label><label>时长（秒）<input id="duration" type="number" min="1" max="60" step="1" value="${s.duration||5}"></label><label>LoRA 增强<select id="lora-preset">${options([['yz_wu','YZ终极篇v2·武戏（推荐 · DMAD 0.8 + MysticXXX 0.35 + 四只兔子武打 + 速度+1 · Beta 12步 6+6 + TST · 0.60x LMS）'],['yz_wu_m45','YZ终极篇v2·武戏 M0.45（A/B实测人脸更稳 · DMAD 0.8 + MysticXXX 0.45 + 四只兔子武打 + 速度+1 · Beta 12步 6+6 + TST · 0.60x LMS）'],['yz_wen','YZ终极篇v2·文戏（DMAD 0.8 + MysticXXX 0.35 · Simple 12步 6+6 · 0.60x LMS）'],['quality','通用修复（LightX2V Turbo + Motion V2 0.6 + Physics 0.6）'],['all4','动作武打 4 合 1（LightX2V Turbo + Combat + Wushu + Motion V2 + Physics）'],['turbo','仅 Turbo 加速（LightX2V 纯加速 · 无画质 LoRA）'],['none','无 Turbo · 原版底模（无蒸馏 · 默认20步）']],s.lora_preset||'quality')}</select></label><label>步数 / 滑窗<select id="step-preset">${options([['auto','自动（FL2VA 8步 / Ref2VA 4步 / 无Turbo 20步）'],['8_5_3','8 步高质量（滑窗 5+3）'],['4_3_1','4 步极速（滑窗 3+1）']],s.step_preset||'auto')}</select></label><label>自定义步数<input id="custom-steps" type="number" min="0" max="60" step="1" value="${s.steps??0}" title="0=按预设自动；填写 1–60 可自定义任意步数（无Turbo推荐16–30步）" placeholder="0=自动"></label><label>SelfLift 防糊精修<select id="selflift">${options([['lms','开启 · LMS v0.1 新二采（YZ终极篇推荐）'],['sharpness','开启 · Sharpness 2000步 FP32（超锐化）'],['1','开启 · 2D+时序 v1（BF16 锐利）'],['3d','开启 · 3D Conv v1（经典 3D 卷积）'],['0','关闭（单阶段直出）']],String(s.selflift??'0'))}</select></label><label>一采预览门控<select id="selflift-stage1-only">${options([['0','关闭（一采+二采连续出成片）'],['1','开启 · 仅一采预览（满意后一键继续二采）']],(s.selflift_stage1_only===true||String(s.selflift_stage1_only)==='1')?'1':'0')}</select></label><label>动作速度滑块 (-10~+10)<input id="speed-slider" type="number" min="-10" max="10" step="0.5" value="${s.speed_slider??''}" title="motion_speed_slider_mmh3_v1.1；留空=自动（YZ武戏默认 +1.0，文戏 0）；填 0 可完全关闭速度增强" placeholder="自动(+1/0)"></label><label>Sigma 调度器<select id="sigma-schedule">${options([['auto','自动（武戏 Beta 12步 / 文戏 Simple 12步）'],['linear','Simple（清爽不油腻 · 推荐12或14步）'],['beta','Beta 0.6,0.6（高动态防虚影 · 推荐12步）']],s.sigma_schedule||'auto')}</select></label><label>TST 防拖影 τ<input id="tst-tau" type="number" min="0" max="1" step="0.05" value="${s.tst_tau??''}" title="SelfLiftAvatarH3TST 帧间防残影校正；留空=自动（武戏默认 0.2，文戏 0）；填 0 关闭" placeholder="自动(0.2/0)"></label>`:`<label>图片长边<select id="image-edge">${options([[1024,'1024 px'],[1536,'1536 px'],[2048,'2048 px']],s.image_edge||1024)}</select></label><label>云端画质<select id="quality">${options([['low','低'],['medium','中'],['high','高']],s.quality||'medium')}</select></label>`}<label>随机种子<input id="seed" type="number" min="-1" max="2147483647" step="1" value="${s.seed??-1}" title="-1为随机，0及以上为指定种子"></label><label>推理显卡<select id="gpu-card">${options([['auto','自动分配（卡 0 / 卡 1）'],['card0','卡 0（0000:02:00.0）'],['card1','卡 1（0000:03:00.0）']],s.gpu_card||'auto')}</select></label></div>${isVideo?`<details class="adv-params yz-lora-panel" id="yz-lora-panel" ${['yz_wu','yz_wu_m45','yz_wen'].includes(s.lora_preset||'quality')?'open':''}><summary>LoRA 独立权重 & MysticXXX 开关（YZ 终极篇实时热加载，改权重 0 重编）</summary><div class="generation-settings adv-grid"><label>MysticXXX 质感<select id="mystic-enable">${options([['auto','自动（按预设开启）'],['on','开启'],['off','关闭（Bypass 跳过）']],s.mystic_enable||'auto')}</select></label><label>MysticXXX 权重<input id="lora-mystic-w" type="number" min="0" max="2" step="0.05" value="${s.lora_mystic_w??''}" title="留空=自动（武戏/文戏 0.35，M0.45 为 0.45）；设为 0 等同关闭" placeholder="自动(0.35/0.45)"></label><label>DMAD 权重<input id="lora-dmad-w" type="number" min="0" max="2" step="0.05" value="${s.lora_dmad_w??''}" title="留空=自动 0.80；设为 0 关闭 DMAD" placeholder="自动(0.80)"></label><label>武打 LoRA 组<select id="fight-loras-enable">${options([['auto','自动（武戏开 / 文戏关）'],['on','开启武打 3 件套'],['off','关闭（Bypass 跳过）']],s.fight_loras_enable||'auto')}</select></label><label>Combat V2 权重<input id="lora-combat-w" type="number" min="0" max="2" step="0.05" value="${s.lora_combat_w??''}" title="H3_Combat_V2；留空=自动 0.65" placeholder="自动(0.65)"></label><label>Motion Repair V2<input id="lora-motion-w" type="number" min="0" max="2" step="0.05" value="${s.lora_motion_w??''}" title="Motion_Repair_V2；留空=自动 0.35" placeholder="自动(0.35)"></label><label>Fight Flow V1<input id="lora-fightflow-w" type="number" min="0" max="2" step="0.05" value="${s.lora_fightflow_w??''}" title="H3_Fight_Flow_V1；留空=自动 0.35" placeholder="自动(0.35)"></label></div></details><details class="adv-params"><summary>高级参数（ComfyUI H3 对齐：Shift / 滑窗 / LoRA 强度）</summary><div class="generation-settings adv-grid"><label>视频 Shift<input id="flow-shift" type="number" min="0" max="24" step="0.5" value="${s.flow_shift??0}" title="0=自动（FL2V Turbo 6.0，Ref2V/原版 12.0）"></label><label>音频 Shift<input id="audio-flow-shift" type="number" min="0" max="12" step="0.5" value="${s.audio_flow_shift??3}" title="默认 3.0"></label><label>LoRA 强度<input id="lora-scale" type="number" min="0.1" max="2.0" step="0.05" value="${s.lora_scale??1.0}" title="默认 1.0"></label><label>滑窗帧数<input id="window-frames" type="number" min="0" max="362" step="17" value="${s.window_frames??0}" title="0=自动（>15s默认124帧）"></label><label>重叠帧数<input id="window-overlap" type="number" min="0" max="124" step="17" value="${s.window_overlap??39}" title="默认 39 帧"></label><label>承接帧数<input id="carry-frames" type="number" min="0" max="39" step="17" value="${s.carry_frames??5}" title="默认 5 帧（PR #17993）"></label><label>全量注意力<select id="dense-attn">${options([['','自动（YZ武戏配方=全量，其它=稀疏加速）'],['1','全量（打戏更清晰，Stage2 约慢 2 倍）'],['0','块稀疏（更快）']],String(s.dense_attn??''))}</select></label><label>一阶段缩放<input id="selflift-lowres-scale" type="number" min="0.35" max="0.75" step="0.05" value="${s.selflift_lowres_scale??''}" title="SelfLift 一阶段分辨率比例；留空=自动（YZ终极篇 0.60，其它 0.50）" placeholder="自动"></label><label>参考视频音轨<select id="ref-video-audio">${options([['1','提取并参考视频原声 (<Audio>)'],['0','仅参考视频画面（忽略音轨）']],String(s.ref_video_include_audio??'1'))}</select></label><label>顺序步数<input id="seq-steps" type="number" min="-1" max="50" step="1" value="${s.sequential_steps??-1}" title="-1=自动（4步→3，8步→5）"></label></div></details>`:''}<div id="model-note" class="model-note"></div><div id="job-live" class="job-live" role="status"></div></div><div class="editor-results-column"><div id="item-results"></div></div></div><div class="generate-bar"><div class="generate-info"><b>${isVideo?'视频完成后自动提取尾帧':'每次生成独立保存结果'}</b>${isVideo?'视频与尾帧会一起保存在此工作空间':'可以切换采用的图片，历史版本一直保留'}</div><div class="generate-bar-btns"><button id="cancel-job-button" class="danger" data-action="cancel" hidden>中止生成 ⏹</button><button id="generate-button" class="primary" data-action="generate">${isVideo?'生成视频':'生成图片'} <span>↗</span></button></div></div></article>`;
  renderReferences();updateModelNote();updateOutputs();
}
function setDraft(values){
  if(!draft)return;Object.assign(draft,values);draftVersion++;if(Object.hasOwn(values,'selected'))selectionDirty=true;
  const el=$('#save-indicator');if(el)el.textContent='保存中…';
  clearTimeout(saveTimer);saveTimer=setTimeout(()=>persistDraft().catch(handleError),700);
}
async function persistDraft(){
  clearTimeout(saveTimer);if(!draft||draftVersion===savedVersion)return saveChain;
  const snapshot=structuredClone(draft),version=draftVersion;
  const body=Object.fromEntries(['name','prompt','provider','refs','settings','position'].map(k=>[k,snapshot[k]]));
  if(selectionDirty)body.selected=snapshot.selected;
  const request=saveChain.catch(()=>{}).then(()=>api('/api/items/'+snapshot.id,{method:'PUT',body:JSON.stringify(body)}));
  saveChain=request;
  try{
    const saved=await request;const index=state.items.findIndex(i=>i.id===saved.id);if(index>=0)state.items[index]=saved;
    if(draft?.id===snapshot.id&&draftVersion===version){savedVersion=version;selectionDirty=false;draft.selected=saved.selected;const el=$('#save-indicator');if(el)el.textContent='已保存'}
    renderList();return saved;
  }catch(error){const el=$('#save-indicator');if(el)el.textContent='保存失败';throw error}
}
function renderReferences(){
  const root=$('#reference-strip');if(!root||!draft)return;
  $('#reference-count').textContent=draft.refs.length?' · '+draft.refs.length+' 项':'';
  let pi=0,vi=0,ai=0;
  root.innerHTML=draft.refs.map((id,index)=>{
    const r=media(id);if(!r)return '';
    const isV=r.mime.startsWith('video/'),isA=r.mime.startsWith('audio/');
    const tag=draft.kind==='shot'?(isV?`<Video ${++vi}>`:isA?`<Audio ${++ai}>`:`<Picture ${++pi}>`):('参考 '+(index+1));
    const thumb=isV?`<video src="${r.url}" muted preload="metadata" style="width:100%;height:100%;object-fit:cover"></video>`:isA?`<div style="width:100%;height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;background:#1e2430;color:#ffd166;font-size:22px;padding:4px"><span>🎵</span><audio src="${r.url}" controls style="width:94%;height:26px;margin-top:4px"></audio></div>`:`<img src="${r.url}" alt="${E(r.name)}">`;
    return `<div class="ref-chip"><div class="ref-image">${thumb}<span class="ref-index">${E(tag)}</span><button class="ref-remove" data-action="remove-ref" data-id="${id}" title="移除此参考">×</button></div><div class="ref-name">${E(r.name)}</div><div class="ref-move"><button data-action="move-ref" data-index="${index}" data-direction="-1" title="向前移" ${index===0?'disabled':''}>←</button><button data-action="move-ref" data-index="${index}" data-direction="1" title="向后移" ${index===draft.refs.length-1?'disabled':''}>→</button></div></div>`
  }).join('')+`<button class="add-ref" data-action="open-references"><span>＋</span>${draft.kind==='shot'?'添加图/视/音参考':'添加参考图'}</button>`;
}
function updateModelNote(){
  if(!draft)return;const p=provider(draft.provider),el=$('#model-note');if(!el)return;
  const mode=draft.settings.mode||'auto',refMode=mode==='reference'||mode==='auto'&&draft.refs.length>0;
  let text=p?`${p.location==='local'?'本地':'云端'} · ${p.model} · 最多 ${p.max_refs} 张参考图。`:'请选择模型。';
  if(p?.id==='gpt-cloud')text+=' 云端图片按至少1MP对齐实际尺寸。';
  const noSeed=p?.kind==='image'&&p.model.startsWith('gpt-image');if($('#seed'))$('#seed').disabled=!!noSeed;
  if($('#gpu-card'))$('#gpu-card').disabled=(p?.location!=='local');if($('#lora-preset'))$('#lora-preset').disabled=(p?.location!=='local');if($('#step-preset'))$('#step-preset').disabled=(p?.location!=='local');
  if(noSeed)text+=' 此模型不支持固定种子，一致性通过基准参考图约束。';
  let warning=false;
  if(multiViewEnabled()){text+=` 多视角需预留1个基准图参考位，整组可额外添加最多 ${Math.max(0,(p?.max_refs||0)-1)} 张图片。`;if(draft.refs.length+1>(p?.max_refs??16))warning=true}
  if(p?.protocol==='comfy-h3'){
    const cvs={'1088p':[1920,1088],'928p':[1664,928],'768p':[1344,768],'640p':[1152,640],'576p':[1024,576],'544p':[960,544],'480p':[832,480],'384p':[640,384]};
    const rk=draft.settings.resolution||'768p',rat=draft.settings.ratio||'16:9',[cw,ch]=cvs[rk]||[1344,768];
    const [pw,ph]=rat==='16:9'?[cw,ch]:rat==='9:16'?[ch,cw]:(()=>{const [a,b]=rat.split(':').map(Number);return a>=b?[Math.max(256,Math.floor(ch*a/b/32)*32),ch]:[ch,Math.max(256,Math.floor(ch*b/a/32)*32)]})();
    const lp=draft.settings.lora_preset||'quality',sl=String(draft.settings.selflift??'0'),slOn=['1','2d','3d','lms','sharpness','true','on'].includes(sl);
    const stTxt=Number(draft.settings.steps)>0?`${draft.settings.steps}步`:lp==='none'?'20步原版':(lp==='yz_wu'||lp==='yz_wu_m45')?(slOn?'SelfLift 6+6=12步 Beta · 0.60x LMS · 速度+1 · TST τ=0.2 · 全量注意力':'Beta 12步 · 速度+1 · TST τ=0.2 · 全量注意力'):lp==='yz_wen'?(slOn?'SelfLift 6+6=12步 Simple · 0.60x LMS · Shift 12':'Simple 12步 · Shift 12'):refMode?(slOn?'SelfLift 4+1=5步':'4步 Ref2V Turbo'):(slOn?'SelfLift 6+3=9步':'8步 FL2V Turbo');
    text+=` 当前实际输出像素：${pw}×${ph}（${rat}）。`;
    if(refMode)text+=` 多图参考将启动本地 H3-Ref2VA Hybrid（FL2VA+Ref2VA b25-49 混合底模，${stTxt}；支持1–9张图，提示词可用 <Picture 1>、<Picture 2> 指定）。`;
    else text+=` 纯文字 / 首尾帧将启动本地 H3-FL2VA（${stTxt}；>15秒自动启用顺序滑窗长镜）。`;
    if(rk==='1088p'&&Number(draft.settings.duration||5)>10)text+=' 1088p 超过 10 秒将自动切入滑窗 + SelfLift（10 秒内均单窗直出）。';
    if(['yz_wu','yz_wu_m45','yz_wen'].includes(lp)){
      const s=draft.settings,optF=(k,d)=>(s[k]!==undefined&&s[k]!==''&&s[k]!==null)?Number(s[k]):d;
      const dw=optF('lora_dmad_w',0.80),me=String(s.mystic_enable||'auto');
      const mw=me==='off'?0:optF('lora_mystic_w',lp==='yz_wu_m45'?0.45:0.35);
      const fe=String(s.fight_loras_enable||'auto'),fOn=fe==='on'||(fe==='auto'&&lp!=='yz_wen');
      const bits=[];
      if(dw>0)bits.push(`DMAD ${dw}`);
      bits.push(mw>0?`MysticXXX ${mw}`:'MysticXXX 已关闭(Bypass)');
      if(fOn)bits.push(`武打(${optF('lora_combat_w',0.65)}/${optF('lora_motion_w',0.35)}/${optF('lora_fightflow_w',0.35)})`);
      else bits.push('武打组已关闭');
      text+=` 动态 LoRA 栈：${bits.join(' + ')}。`;
    }
    const s1Only=(draft.settings.selflift_stage1_only===true||String(draft.settings.selflift_stage1_only)==='1');
    if(s1Only){
      if(!slOn){text+=' 「仅一采预览」需要先开启 SelfLift 防糊精修（如 LMS v0.1）。';warning=true}
      else text+=' 已开启「仅一采预览」：先出低清带声预览并缓存潜空间，满意后直接在右侧结果卡点「继续二采」接力精修，不重跑一采。';
    }
    if(mode==='first_last')text+=' 第一张作为首帧，第二张作为尾帧。';
  }
  if(p?.protocol==='openai-video'&&p.max_refs>1)text+=' 多图能力取决于服务端是否接受重复 input_reference 字段。';
  if(draft.refs.length>(p?.max_refs??16)){text+=' 当前参考图数量超出上限。';warning=true}
  el.textContent=text;el.classList.toggle('warning',warning);
}
function resultCards(items,selected){return `<div class="result-strip">${items.map(m=>`<div class="result-card ${m.id===selected?'selected':''}"><button class="result-media" data-action="preview" data-id="${m.id}" title="${E(m.file_path||m.name)}" style="width:100%;padding:0">${m.mime.startsWith('video/')?`<video src="${m.url}" poster="${state.media.find(t=>t.kind==='tail'&&t.source===m.id)?.url||''}" preload="metadata" muted></video>`:`<img src="${m.url}" alt="${E(m.name)}" loading="lazy">`}<span class="result-kind ${m.metadata?.stage1_preview?'kind-stage1':m.metadata?.stage2_refined?'kind-stage2':''}">${m.metadata?.view?(assetViewNames[m.metadata.asset_kind]||[]).find(v=>v[0]===m.metadata.view)?.[1]||'图片':m.kind==='tail'?'尾帧':m.metadata?.stage1_preview?(m.metadata.stage2_done?'一采·已精修':'一采预览'):m.metadata?.stage2_refined?'二采成片':m.kind==='video'?'视频':m.id===selected?'已采用':'图片'}</span></button>${m.metadata?.layout_problem?`<p class="layout-warning">${E(m.metadata.layout_problem)} · 已阻止作为基准</p>`:''}${m.file_path?`<div class="muted" style="font-size:11px;padding:4px 8px 0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;user-select:all" title="${E(m.file_path)}">${E(m.file_path)}</div>`:''}<div class="result-actions">${m.metadata?.stage1_preview&&m.metadata?.stage1_cache_exists?`<button class="resume-stage2-btn" data-action="resume-stage2" data-id="${m.id}" title="直接接力一采缓存跑 LMS 放大 + Stage 2，不重跑一采">${m.metadata.stage2_done?'再跑二采':'继续二采 → '+(m.metadata.target_resolution||'高分')}</button>`:''}${m.kind==='tail'?`<button data-action="use-tail" data-id="${m.id}">接着创作</button>`:draft&&m.target===draft.id?`<button data-action="select-result" data-id="${m.id}">${m.id===selected?'已采用':'采用'}</button>`:`<button data-action="preview" data-id="${m.id}">查看</button>`}${m.file_path?`<button data-action="copy-path" data-path="${E(m.file_path)}">路径</button>`:''}<a href="${m.url}?download=true">下载</a><button class="media-delete" data-action="delete-media" data-id="${m.id}">删除</button></div></div>`).join('')}</div>`}
function updateOutputs(){
  updateAssetViews();
  if(!draft||!$('#preview-container'))return;
  updateSceneDetails();
  const item=state.items.find(i=>i.id===draft.id),selected=media(item?.selected||draft.selected);
  if(item?.selected&&draftVersion===savedVersion)draft.selected=item.selected;
  const root=$('#preview-container');
  const poster=state.media.find(m=>m.kind==='tail'&&m.source===selected?.id);
  const signature=(selected?.id||'empty')+(poster?.id||'')+'|'+(selected?.metadata?.stage2_done?'1':'0')+'|'+(selected?.metadata?.stage1_cache_exists?'1':'0');
  if(root.dataset.signature!==signature){
    root.dataset.signature=signature;
    const s1Action=(selected?.metadata?.stage1_preview&&selected?.metadata?.stage1_cache_exists)?`<button class="primary resume-stage2-hero" data-action="resume-stage2" data-id="${selected.id}" title="直接接力一采缓存跑 LMS 放大 + Stage 2，不重跑一采">${selected.metadata.stage2_done?'重新跑二采精修':'满意，继续二采 → '+(selected.metadata.target_resolution||'高分')} ↗</button>`:'';
    root.innerHTML=`<div class="preview-stage">${selected?(selected.mime.startsWith('video/')?`<video controls src="${selected.url}" ${poster?`poster="${poster.url}"`:''} preload="metadata"></video>`:`<img src="${selected.url}" alt="${E(selected.name)}">`):`<div class="stage-empty"><div class="frame-symbol">${draft.kind==='shot'?'▷':'＋'}</div><span>${draft.kind==='shot'?'你的下一段画面，从这里开始':'等待第一张'+labels[draft.kind]+'图片'}</span><small>${draft.kind==='shot'?'文字 / 多图参考 / 首尾帧':'生成图片或采用已有参考图'}</small></div>`}</div><div class="stage-caption"><span>${selected?(selected.metadata?.stage1_preview?'一采预览（待审核）':'当前采用的结果'):'预览区'}${selected?' · '+date(selected.created):''}</span><span style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">${s1Action}${selected?`<button class="text-link" data-action="preview" data-id="${selected.id}">查看 / 下载 ↗</button> <button class="text-link media-delete" data-action="delete-media" data-id="${selected.id}">删除</button>`:draft.kind!=='shot'?'<button class="text-link" data-action="adopt-reference">采用已有图片</button>':''}</span></div>${selected?.file_path?`<div class="stage-caption" style="margin-top:4px;font-size:12px;gap:8px"><code style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;user-select:all;opacity:.85" title="${E(selected.file_path)}">${E(selected.file_path)}</code><button class="text-link" data-action="copy-path" data-path="${E(selected.file_path)}">复制路径</button></div>`:''}`;
  }
  const outputs=state.media.filter(m=>m.target===draft.id);
  const results=$('#item-results'),resultsSig=outputs.map(m=>m.id+(m.metadata?.stage2_done?'d':'')+(m.metadata?.stage1_cache_exists?'c':'')).join(',')+'|'+selected?.id;
  if(results&&results.dataset.signature!==resultsSig){results.dataset.signature=resultsSig;results.innerHTML=outputs.length?`<div class="result-heading"><span>所有结果 <span class="muted">${outputs.length}</span></span><span class="muted">保留每一次创作</span></div>`+resultCards(outputs,selected?.id):''}
  const job=activeJob(draft.id)||itemJobs(draft.id)[0],live=$('#job-live'),button=$('#generate-button');
  if(live){live.classList.toggle('error',['failed','interrupted'].includes(job?.status));live.innerHTML=job?`${['queued','running'].includes(job.status)?'<span class="spinner"></span>':''}${E(job.message)}`:''}
  const act=activeJob(draft.id),cbtn=$('#cancel-job-button');
  if(cbtn){cbtn.hidden=!act;if(act)cbtn.dataset.id=act.id;}
  const isS1Only=draft.kind==='shot'&&(draft.settings.selflift_stage1_only===true||String(draft.settings.selflift_stage1_only)==='1');
  if(button){button.disabled=!!act;button.innerHTML=act?'任务处理中…':(draft.kind==='shot'?(isS1Only?'生成一采预览':'生成视频'):multiViewEnabled()?(draft.kind==='character'?'生成整组 3 张':'生成整组 2 张'):'生成图片')+' <span>↗</span>'}
}

async function switchView(next){await persistDraft();view=next;search='';draft=null;localStorage.setItem('fs-view',view);updateNavigation();render()}
async function selectItem(id){if(draft?.id===id)return;await persistDraft();const item=state.items.find(i=>i.id===id);if(!item)return;draft=structuredClone(item);draftVersion=0;savedVersion=0;selectionDirty=false;renderList();renderEditor()}
function openCreate(kind){createMode=kind;duplicateSourceId='';$('#create-title').textContent=kind==='workspace'?'新建工作空间':'新建'+labels[kind];$('#create-form button[type="submit"]').textContent='创建';$('#create-name').value='';$('#create-dialog').showModal();$('#create-name').focus()}
function openDuplicate(id){
  const src=draft?.id===id?draft:state.items.find(i=>i.id===id);
  if(!src)return;
  createMode='duplicate';duplicateSourceId=id;
  $('#create-title').textContent='复制'+labels[src.kind];
  $('#create-form button[type="submit"]').textContent='确认复制';
  const inp=$('#create-name');inp.value=src.name+' - 副本';
  $('#create-dialog').showModal();inp.focus();inp.select();
}
async function createItem(event){
  event.preventDefault();const name=$('#create-name').value.trim();if(!name)return;
  const button=$('#create-form button[type="submit"]');button.disabled=true;
  try{
    await persistDraft();
    if(createMode==='workspace'){
      const result=await api('/api/workspaces',{method:'POST',body:JSON.stringify({name})});workspace=result.id;localStorage.setItem('fs-workspace',workspace);draft=null;await refresh(true);
    }else if(createMode==='duplicate'){
      const srcId=duplicateSourceId;duplicateSourceId='';
      const item=await api('/api/items/'+srcId+'/duplicate',{method:'POST',body:JSON.stringify({name})});
      await refresh(true);
      const fresh=state.items.find(i=>i.id===item.id)||item;
      draft=structuredClone(fresh);draftVersion=0;savedVersion=0;selectionDirty=false;view=fresh.kind;
      updateNavigation();render();
      toast(`已复制分镜「${fresh.name}」（提示词、参考图与全部参数已保留）`);
    }else{
      const item=await api('/api/items',{method:'POST',body:JSON.stringify({workspace,name,kind:createMode})});state.items.push(item);draft=structuredClone(item);draftVersion=0;savedVersion=0;view=createMode;updateNavigation();render();$('#prompt')?.focus();
    }
    $('#create-dialog').close();
  }finally{button.disabled=false}
}

function openReferences(adopt=false){
  if(!draft)return;referenceSelection=adopt?[]:[...draft.refs];$('#reference-dialog').dataset.adopt=adopt?'true':'false';$('#reference-search').value='';$('#reference-filter').value='all';$('#reference-done').textContent=adopt?'采用选中图片':'添加选中图片';renderReferencePicker();$('#reference-dialog').showModal();
}
function renderReferencePicker(){
  const filter=$('#reference-filter').value,q=$('#reference-search').value.toLowerCase();
  const imageTypes=new Map();
  state.items.filter(i=>i.kind!=='shot').forEach(i=>{if(i.selected)imageTypes.set(i.selected,i.kind);state.media.filter(m=>m.target===i.id&&m.mime.startsWith('image/')).forEach(m=>imageTypes.set(m.id,i.kind))});
  const allowAV=(draft?.kind==='shot'&&$('#reference-dialog').dataset.adopt!=='true');
  const images=state.media.filter(m=>{
    const okMime=allowAV?m.mime.startsWith('image/')||m.mime.startsWith('video/')||m.mime.startsWith('audio/'):m.mime.startsWith('image/');
    if(!okMime||!m.name.toLowerCase().includes(q))return false;
    if(filter==='all')return true;
    if(filter==='ref_video')return m.mime.startsWith('video/');
    if(filter==='ref_audio')return m.mime.startsWith('audio/');
    return (imageTypes.get(m.id)||m.kind)===filter;
  });
  $('#reference-grid').innerHTML=images.length?images.map(m=>{
    const isV=m.mime.startsWith('video/'),isA=m.mime.startsWith('audio/');
    const thumb=isV?`<video src="${m.url}" muted preload="metadata" style="width:100%;height:110px;object-fit:cover"></video>`:isA?`<div style="width:100%;height:110px;display:flex;align-items:center;justify-content:center;background:#1e2430;color:#ffd166;font-size:28px">🎵 音频</div>`:`<img src="${m.url}" alt="${E(m.name)}" loading="lazy">`;
    const kindLbl=isV?'参考视频':isA?'参考音频':(labels[imageTypes.get(m.id)||m.kind]||'图片');
    return `<button class="reference-option ${referenceSelection.includes(m.id)?'chosen':''}" data-reference="${m.id}" title="${E(m.name)}">${thumb}${referenceSelection.includes(m.id)?`<span class="check">${referenceSelection.indexOf(m.id)+1}</span>`:''}<div class="reference-name">${E(m.name)}<br><span class="muted">${E(kindLbl)}</span></div></button>`;
  }).join(''):'<div class="small-empty">这里还没有素材。可直接上传图片、参考视频或参考音频。</div>';
  $('#reference-selection').textContent='已选择 '+referenceSelection.length+' 项';
}
async function finishReferences(){
  if($('#reference-dialog').dataset.adopt==='true'){
    if(referenceSelection.length!==1)throw new Error('请选择一张作为当前形象');
    setDraft({selected:referenceSelection[0]});await persistDraft();
  }else{
    setDraft({refs:[...referenceSelection]});autoReferenceResolution();await persistDraft();
  }
  $('#reference-dialog').close();renderReferences();updateModelNote();updateOutputs();
}
function autoReferenceResolution(){
  // Native Gaudi2 FP8 H3-Ref2VA supports all H3 resolutions (768p/640p/576p/544p/480p); keep user's chosen resolution.
}
async function uploadReferences(input){
  const files=[...input.files];if(!files.length)return;
  const button=$('#reference-done');button.disabled=true;
  try{
    for(const file of files){const form=new FormData();form.append('file',file);const m=await api('/api/upload?workspace='+workspace,{method:'POST',body:form});state.media.unshift(m);referenceSelection.push(m.id);renderReferencePicker()}
    toast('已上传 '+files.length+' 张图片');
  }finally{button.disabled=false;input.value=''}
}

function preview(id){
  const m=media(id);if(!m)return;$('#preview-title').textContent=m.name;
  $('#preview-body').innerHTML=(m.mime.startsWith('video/')?`<video controls autoplay src="${m.url}"></video>`:m.mime.startsWith('audio/')?`<audio controls autoplay src="${m.url}" style="width:100%;margin:24px 0"></audio>`:`<img src="${m.url}" alt="${E(m.name)}">`)+`${m.file_path?`<div style="margin-top:8px;font-size:12px;display:flex;align-items:center;gap:8px;flex-wrap:wrap"><span class="muted">存储位置：</span><code style="user-select:all;word-break:break-all">${E(m.file_path)}</code><button class="text-link" data-preview-copy-path="${E(m.file_path)}">复制路径</button></div>`:''}<div class="preview-footer"><span>${date(m.created)}${m.kind==='tail'?' · 已保存在工作空间，可在参考图选择器中引用':''}</span><div class="page-heading-actions">${m.metadata?.stage1_preview&&m.metadata?.stage1_cache_exists?`<button class="primary" data-preview-resume="${m.id}">${m.metadata.stage2_done?'重新二采精修':'满意，继续二采 → '+(m.metadata.target_resolution||'高分')} ↗</button>`:''}${m.kind==='video'&&!m.metadata?.stage1_preview?`<button class="secondary" data-preview-tail="${m.id}">重新提取尾帧</button>`:''}<button class="danger" data-preview-delete="${m.id}">删除文件</button><a class="secondary" href="${m.url}?download=true">下载文件 ↓</a></div></div>`;
  $('#preview-dialog').showModal();
}
async function useTail(id){
  await persistDraft();const m=media(id);if(!m)return;
  const item=await api('/api/items',{method:'POST',body:JSON.stringify({workspace,kind:'shot',name:'续镜 · '+m.name.replace(/ · 尾帧$/,'')})});
  view='shot';state.items.push(item);draft=structuredClone(item);draftVersion=0;savedVersion=0;setDraft({refs:[id],settings:{mode:'first',resolution:'768p',duration:5,ratio:'16:9',seed:-1}});await persistDraft();updateNavigation();render();$('#prompt').focus();toast('已创建续镜，尾帧作为首帧。请填写下一段提示词。');
}
function renderTail(){
  const el=$('#tail-gallery');if(!el)return;const tails=state.media.filter(m=>m.kind==='tail');
  const signature=tails.map(m=>m.id).join(',');if(el.dataset.signature===signature)return;el.dataset.signature=signature;
  el.innerHTML=tails.length?`<div class="gallery">${tails.map(m=>`<article class="gallery-card"><button class="gallery-image" data-action="preview" data-id="${m.id}"><img src="${m.url}" alt="${E(m.name)}" loading="lazy"></button><div class="gallery-body"><h3>${E(m.name)}</h3><p>${date(m.created)}</p>${m.file_path?`<p class="muted" style="font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;user-select:all" title="${E(m.file_path)}">${E(m.file_path)}</p>`:''}<div class="gallery-actions"><button class="text-link" data-action="use-tail" data-id="${m.id}">用作下一镜首帧 ↗</button>${m.file_path?`<button class="text-link" data-action="copy-path" data-path="${E(m.file_path)}">复制路径</button>`:''}<a class="text-link" href="${m.url}?download=true">下载</a><button class="text-link media-delete" data-action="delete-media" data-id="${m.id}">删除</button></div></div></article>`).join('')}</div>`:empty('下一镜的起点，会在这里出现','视频生成完成后，自动提取最后一帧并保存。你可以将它作为下一镜首帧，也可以加入多图参考。','<button class="primary" data-action="go-shots">创建分镜 ↗</button>');
}
function updateHistory(){
  const el=$('#history-list');if(!el)return;
  const signature=state.jobs.map(j=>j.id+j.status+j.message+j.outputs.join(',')).join('|')+'|'+state.media.map(m=>m.id).join(',');if(el.dataset.signature===signature)return;
  // Preserve expanded request snapshots while refreshing progress.
  const openIds=$$('details[open]',el).map(d=>d.dataset.job);el.dataset.signature=signature;
  el.innerHTML=state.jobs.length?state.jobs.map(j=>{
    const s=j.snapshot,output=j.outputs.map(media).filter(Boolean);
    return `<article class="history-card"><div class="history-top"><h3>${E(s.name)}</h3>${badge(j)}<time>${date(j.created)}</time></div><div class="history-message ${j.status==='failed'?'error':''}">${E(j.message)}</div><details data-job="${j.id}" ${openIds.includes(j.id)?'open':''}><summary>查看原始提示词与参数</summary><div class="history-prompt">${E(s.prompt)}</div>${s.workflow?`<div class="history-view-prompts">${s.workflow.steps.map(step=>`<details><summary>${E(step.label)} · 实际发送提示词</summary><div class="history-prompt">${E(step.prompt)}</div></details>`).join('')}</div>`:''}<div class="history-hash">SHA-256 · ${E(s.prompt_sha256)}</div><p>${E(s.model)} · ${E(JSON.stringify(s.settings))}</p><div class="history-refs">${s.refs.map((id,index)=>{const m=media(id);return m?`<button data-action="preview" data-id="${id}" title="${E('<Picture '+(index+1)+'> · '+m.name)}"><img src="${m.url}" alt="${E(m.name)}"></button>`:''}).join('')}</div><div class="dialog-actions"><button class="text-link" data-action="copy-prompt" data-id="${j.id}">复制提示词原文</button><button class="secondary" data-action="load-job" data-id="${j.id}">载入这次参数</button></div></details>${output.length?resultCards(output,null):''}<div class="dialog-actions">${['queued','running'].includes(j.status)?`<button class="danger" data-action="cancel" data-id="${j.id}">中止任务</button>`:`<button class="quiet" data-action="delete-job" data-id="${j.id}">删除记录与文件</button>`}</div></article>`
  }).join(''):empty('每次尝试，都值得留下','开始一次图片或视频生成后，在这里查看进度、原始请求和结果。');
}
function renderSettings(){
  $('#content').innerHTML=heading('<button class="secondary" data-action="check-models">检查连接</button>')+`<div class="settings-section"><div class="settings-intro">本地 Qwen 图片与 H3 视频沿用服务器已有模型和计算卡，按任务切换。云端 GPT 图片沿用现有凭据。提示词直接发送到你选定的模型。<br>当前没有预设云端视频模型；可在下方添加 OpenAI 兼容的视频服务。API 密钥只保存在服务器，不会返回浏览器或包含在工作空间导出中。</div><div class="provider-list">${state.providers.map(p=>`<div class="provider-row"><div class="provider-type">${p.kind==='video'?'▷':'▧'}</div><div class="provider-info"><h3>${E(p.name)} <span class="badge">${p.location==='local'?'本地':'云端'}</span></h3><p>${E(p.model)} · ${p.kind==='video'?'视频':'图片'} · 最多 ${p.max_refs} 张参考图</p><small id="provider-health-${p.id}">${p.has_key?'已配置凭据':p.location==='local'?'使用已有本地后端':'未配置密钥'}</small></div>${!['qwen-local','gpt-cloud','h3-local'].includes(p.id)?`<button class="secondary" data-action="edit-provider" data-id="${p.id}">编辑</button>`:''}</div>`).join('')}</div><form id="provider-form" class="settings-form"><h2 id="provider-form-title">添加模型连接</h2><div class="form-grid"><label>显示名称<input name="name" required placeholder="例如：我的云端视频"></label><label>接入方式<select name="protocol"><option value="openai-video">视频 · OpenAI multipart 协议</option><option value="json-video">视频 · JSON images 协议</option><option value="openai-image">图片 · OpenAI JSON 协议</option></select></label><label class="wide">API 基础地址（包含 /v1，不含 /videos）<input name="base_url" type="url" required placeholder="https://你的服务地址/v1"></label><label>模型名称<input name="model" required placeholder="填写服务商提供的准确模型ID"></label><label>API 密钥<input name="api_key" type="password" autocomplete="new-password" placeholder="仅保存在服务器；编辑时留空则保留"></label><label>服务位置<select name="location"><option value="cloud">云端</option><option value="local">本地 / 局域网</option></select></label><label>模型支持的最多参考图数<input name="max_refs" type="number" min="0" max="16" value="1" required></label></div><div class="form-help">OpenAI 视频协议：POST /videos，使用 model / prompt / seconds / size，图片按 input_reference 上传；多图需要服务端支持重复字段。JSON 视频协议：POST /videos，使用 model / prompt / duration / aspect_ratio / images。两者均通过 GET /videos/{id} 查询，支持结果URL或 /content 下载。请按服务商协议选择，图片数量不会被静默裁减。</div><div class="dialog-actions"><button type="button" class="secondary" data-action="reset-provider">清空</button><button type="submit" class="primary">保存模型连接</button></div></form></div>`;
  providerEdit='';
}
async function saveProvider(form){
  const button=$('button[type="submit"]',form);button.disabled=true;
  try{const body=Object.fromEntries(new FormData(form));body.max_refs=Number(body.max_refs);if(providerEdit)body.id=providerEdit;await api('/api/providers',{method:'POST',body:JSON.stringify(body)});toast('模型连接已保存');await refresh(true)}finally{button.disabled=false}
}

$('#content').addEventListener('input',event=>{
  const id=event.target.id;if(id==='item-search'){search=event.target.value;renderList();return}
  if(event.target.dataset.sceneWall){setDraft({settings:{...draft.settings,scene_walls:{...draft.settings.scene_walls,[event.target.dataset.sceneWall]:event.target.value}}});return}
  if(id==='scene-brief'){setDraft({settings:{...draft.settings,scene_brief:event.target.value}});return}
  if(id==='prompt')setDraft({prompt:event.target.value});
  if(id==='item-name')setDraft({name:event.target.value});
});
$('#content').addEventListener('change',event=>{
  if(!draft)return;const id=event.target.id;
  if(id==='asset-view-mode'){setDraft({settings:{...draft.settings,multi_view:event.target.value==='multi'}});renderEditor();return}
  if(id==='asset-baseline'){setDraft({settings:{...draft.settings,baseline_id:event.target.value}});updateAssetViews();return}
  if(id==='model'){setDraft({provider:event.target.value});autoReferenceResolution();updateModelNote();return}
  const settingIds={'ratio':'ratio','mode':'mode','resolution':'resolution','duration':'duration','image-edge':'image_edge','quality':'quality','seed':'seed','gpu-card':'gpu_card','lora-preset':'lora_preset','step-preset':'step_preset','custom-steps':'steps','flow-shift':'flow_shift','audio-flow-shift':'audio_flow_shift','lora-scale':'lora_scale','window-frames':'window_frames','window-overlap':'window_overlap','carry-frames':'carry_frames','seq-steps':'sequential_steps','selflift':'selflift','selflift-stage1-only':'selflift_stage1_only','tst-tau':'tst_tau','dense-attn':'dense_attn','sigma-schedule':'sigma_schedule','speed-slider':'speed_slider','selflift-lowres-scale':'selflift_lowres_scale','ref-video-audio':'ref_video_include_audio','mystic-enable':'mystic_enable','lora-mystic-w':'lora_mystic_w','lora-dmad-w':'lora_dmad_w','fight-loras-enable':'fight_loras_enable','lora-combat-w':'lora_combat_w','lora-motion-w':'lora_motion_w','lora-fightflow-w':'lora_fightflow_w'};
  if(settingIds[id]){
    const value=id==='selflift-stage1-only'?(event.target.value==='1'):(['duration','image-edge','seed'].includes(id)?Number(event.target.value):event.target.value);
    setDraft({settings:{...draft.settings,[settingIds[id]]:value}});
    if(id==='lora-preset'&&$('#yz-lora-panel'))$('#yz-lora-panel').open=['yz_wu','yz_wu_m45','yz_wen'].includes(value);
    if(id==='mode')autoReferenceResolution();updateModelNote();updateOutputs();
  }
});
$('#content').addEventListener('submit',event=>{if(event.target.id==='provider-form'){event.preventDefault();saveProvider(event.target).catch(handleError)}});

async function action(name,button){
  const id=button.dataset.id;
  if(name==='scene-details')return startSceneDetails(button);
  if(name==='apply-scene-details'){const job=(state.scene_details||[]).find(j=>j.id===id);if(job)return applySceneDetails(job,true);return}
  if(name==='create')return openCreate(view);
  if(name==='select-item')return selectItem(id);
  if(name==='duplicate-item')return openDuplicate(id||draft?.id);
  if(name==='go-shots')return switchView('shot');
  if(name==='preview')return preview(id);
  if(name==='open-references')return openReferences();
  if(name==='adopt-reference')return openReferences(true);
  if(name==='remove-ref'){setDraft({refs:draft.refs.filter(x=>x!==id)});renderReferences();updateModelNote();return}
  if(name==='move-ref'){const refs=[...draft.refs],i=Number(button.dataset.index),j=i+Number(button.dataset.direction);[refs[i],refs[j]]=[refs[j],refs[i]];setDraft({refs});renderReferences();return}
  if(name==='view-prompts')return showViewPrompts();
  if(name==='delete-media')return requestMediaDelete(id);
  if(name==='generate-view'){
    button.disabled=true;try{if(button.dataset.viewKey===assetViewNames[draft.kind]?.[0][0])setDraft({settings:{...draft.settings,baseline_id:null}});await persistDraft();await api('/api/items/'+draft.id+'/generate',{method:'POST',body:JSON.stringify({view:button.dataset.viewKey,baseline:button.dataset.baseline||null})});toast('已提交单个视角，完成后自动保存');await refresh()}finally{updateAssetViews()}return;
  }
  if(name==='generate'){
    button.disabled=true;
    try{if(multiViewEnabled())setDraft({settings:{...draft.settings,baseline_id:null}});await persistDraft();await api('/api/items/'+draft.id+'/generate',{method:'POST'});toast('已提交任务，完成后会自动保存');await refresh();updateOutputs()}finally{if(!activeJob(draft?.id))button.disabled=false}return;
  }
  if(name==='delete-item'){deleteId=draft.id;deleteKind='item';$('#confirm-dialog h2').textContent='彻底删除此项及文件？';$('#confirm-dialog p').textContent='将同时从服务器磁盘删除该项目下生成的所有图片和视频文件（不可恢复）。';$('#confirm-dialog').showModal();return}
  if(name==='copy-path'){
    const p=button.dataset.path||'';if(!p)return;
    if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(p);toast('已复制路径：'+p)}
    else{const t=document.createElement('textarea');t.value=p;document.body.append(t);t.select();const ok=document.execCommand('copy');t.remove();toast(ok?'已复制路径：'+p:'请手动选中复制路径',!ok)}return;
  }
  if(name==='select-result'){setDraft({selected:id});await persistDraft();updateOutputs();return}
  if(name==='use-tail')return useTail(id);
  if(name==='resume-stage2'){
    button.disabled=true;
    try{
      await api('/api/media/'+id+'/resume-stage2',{method:'POST'});
      toast('已提交二采精修（直接接力一采缓存，跳过一采）');
      await refresh();updateOutputs();
    }finally{button.disabled=false}
    return;
  }
  if(name==='copy-prompt'){
    const j=state.jobs.find(j=>j.id===id);if(!j)return;
    if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(j.snapshot.prompt);toast('已复制原始提示词')}
    else{const text=document.createElement('textarea');text.value=j.snapshot.prompt;document.body.append(text);text.select();const copied=document.execCommand('copy');text.remove();toast(copied?'已复制原始提示词':'请展开并手动复制提示词',!copied)}return;
  }
  if(name==='load-job'){
    const job=state.jobs.find(j=>j.id===id),item=state.items.find(i=>i.id===job?.target);if(!item)throw new Error('原始项目已删除，提示词仍可展开复制');
    await persistDraft();view=item.kind;draft=structuredClone(item);draftVersion=0;savedVersion=0;
    setDraft(Object.fromEntries(['prompt','provider','refs','settings'].map(k=>[k,structuredClone(job.snapshot[k])])));await persistDraft();updateNavigation();render();toast('已载入历史参数，可修改后再次生成');return;
  }
  if(name==='cancel'){await api('/api/jobs/'+id+'/cancel',{method:'POST'});await refresh();return}
  if(name==='delete-job'){
    if(!confirm('确认删除这条生成记录（含参数快照）以及它生成保存的图片/视频文件？'))return;
    const r=await api('/api/jobs/'+id+'?delete_files=true',{method:'DELETE'});
    toast(`已删除记录及 ${r.deleted_files||0} 个文件`);
    await refresh(true);return;
  }
  if(name==='clear-history-records'){
    if(!confirm('确认清除当前工作空间所有已结束的生成记录与参数？（保留已生成的图片/视频文件，不影响运行中任务）'))return;
    const r=await api('/api/jobs/clear',{method:'POST',body:JSON.stringify({workspace,delete_files:false})});
    toast(`已清除 ${r.removed_jobs||0} 条生成记录`);
    await refresh(true);return;
  }
  if(name==='clear-history-all'){
    if(!confirm('确认清除当前工作空间所有已结束的生成记录、参数快照，并永久删除对应的图片/视频文件？（不影响正在运行/排队的任务）'))return;
    const r=await api('/api/jobs/clear',{method:'POST',body:JSON.stringify({workspace,delete_files:true})});
    toast(`已清除 ${r.removed_jobs||0} 条记录，删除 ${r.deleted_files||0} 个文件`);
    await refresh(true);return;
  }
  if(name==='check-models'){
    button.disabled=true;try{const results=await api('/api/providers/health');results.forEach(r=>{const el=$('#provider-health-'+r.id);if(el){el.textContent=r.message;el.classList.toggle('error',!r.available)}});toast('连接检查完成，没有发起生成')}finally{button.disabled=false}return;
  }
  if(name==='edit-provider'){
    const p=provider(id),form=$('#provider-form');providerEdit=id;
    for(const key of ['name','protocol','base_url','model','max_refs','location'])form.elements[key].value=p[key];
    form.elements.api_key.value='';$('#provider-form-title').textContent='编辑模型连接';form.elements.name.focus();return;
  }
  if(name==='reset-provider'){providerEdit='';$('#provider-form').reset();$('#provider-form-title').textContent='添加模型连接';return}
}
$('#content').addEventListener('click',event=>{const button=event.target.closest('[data-action]');if(button)action(button.dataset.action,button).catch(handleError)});
$$('[data-view]').forEach(button=>button.addEventListener('click',()=>switchView(button.dataset.view).catch(handleError)));
$('#add-workspace').addEventListener('click',()=>openCreate('workspace'));
$('#delete-workspace').addEventListener('click',()=>{
  if(state.workspaces.length<=1)return toast('至少保留一个工作空间，无法删除最后一个',true);
  const cur=state.workspaces.find(w=>w.id===workspace);
  const wsName=cur?cur.name:workspace;
  const activeCount=state.jobs.filter(j=>['queued','running'].includes(j.status)).length;
  if(activeCount>0)return toast(`当前工作空间还有 ${activeCount} 个正在运行/排队的任务，请先中止后再删除`,true);
  deleteId=workspace;deleteKind='workspace';
  $('#confirm-dialog h2').textContent=`彻底删除工作空间「${wsName}」？`;
  $('#confirm-dialog p').textContent=`将永久删除该工作空间及其全部资产：${state.items.length} 个项目、${state.media.length} 个图片/视频/音频文件、${state.jobs.length} 条生成记录、AI 对话以及关联的超分/调色文件，并从服务器磁盘彻底移除（不可恢复）。`;
  $('#confirm-dialog').showModal();
});
$('#workspace').addEventListener('change',async event=>{try{await persistDraft();workspace=event.target.value;localStorage.setItem('fs-workspace',workspace);draft=null;await refresh(true)}catch(error){handleError(error)}});
$('#create-form').addEventListener('submit',event=>createItem(event).catch(handleError));
$$('.close-dialog').forEach(button=>button.addEventListener('click',()=>button.closest('dialog').close()));
$('#preview-dialog').addEventListener('close',()=>{$('#preview-body').innerHTML=''});
$('#reference-search').addEventListener('input',renderReferencePicker);
$('#reference-filter').addEventListener('change',renderReferencePicker);
$('#reference-upload').addEventListener('change',event=>uploadReferences(event.target).catch(handleError));
$('#reference-grid').addEventListener('click',event=>{const button=event.target.closest('[data-reference]');if(!button)return;const id=button.dataset.reference;referenceSelection=referenceSelection.includes(id)?referenceSelection.filter(x=>x!==id):$('#reference-dialog').dataset.adopt==='true'?[id]:[...referenceSelection,id];renderReferencePicker()});
$('#reference-done').addEventListener('click',()=>finishReferences().catch(handleError));
$('#confirm-delete').addEventListener('click',async()=>{try{clearTimeout(saveTimer);if(deleteKind==='workspace'){const r=await api('/api/workspaces/'+encodeURIComponent(deleteId),{method:'DELETE'});$('#confirm-dialog').close();if($('#preview-dialog').open)$('#preview-dialog').close();workspace=r.next_workspace||'default';localStorage.setItem('fs-workspace',workspace);if(new URLSearchParams(location.search).has('workspace')){const u=new URL(location.href);u.searchParams.set('workspace',workspace);history.replaceState(null,'',u)}draft=null;draftVersion=0;savedVersion=0;selectionDirty=false;await refresh(true);toast(`已删除工作空间「${r.name||''}」及 ${r.deleted_items||0} 个项目、${r.deleted_files||0} 个磁盘文件`);return}await persistDraft();await api('/api/'+(deleteKind==='media'?'media/':'items/')+deleteId,{method:'DELETE'});$('#confirm-dialog').close();if($('#preview-dialog').open)$('#preview-dialog').close();draft=null;await refresh(true);toast(deleteKind==='media'?'文件已从磁盘删除，关联参考已清理':'已删除项目及磁盘上的生成文件')}catch(error){handleError(error)}});
$('#preview-body').addEventListener('click',async event=>{const cp=event.target.closest('[data-preview-copy-path]');if(cp){const p=cp.dataset.previewCopyPath||'';if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(p);toast('已复制路径：'+p)}else{const t=document.createElement('textarea');t.value=p;document.body.append(t);t.select();const ok=document.execCommand('copy');t.remove();toast(ok?'已复制路径：'+p:'请手动选中复制路径',!ok)}return}const del=event.target.closest('[data-preview-delete]');if(del){requestMediaDelete(del.dataset.previewDelete);return}const res2=event.target.closest('[data-preview-resume]');if(res2){res2.disabled=true;try{await api('/api/media/'+res2.dataset.previewResume+'/resume-stage2',{method:'POST'});$('#preview-dialog').close();toast('已提交二采精修（直接接力一采缓存，跳过一采）');await refresh();updateOutputs()}catch(error){handleError(error)}finally{res2.disabled=false}return}const button=event.target.closest('[data-preview-tail]');if(!button)return;button.disabled=true;try{await api('/api/media/'+button.dataset.previewTail+'/tail',{method:'POST'});toast('尾帧已重新提取并保存');await refresh()}catch(error){handleError(error)}finally{button.disabled=false}});
$('#theme').addEventListener('click',()=>{document.body.classList.toggle('light');localStorage.setItem('fs-theme',document.body.classList.contains('light')?'light':'dark');$('#theme').textContent=document.body.classList.contains('light')?'深色':'浅色'});
$('#density').addEventListener('click',()=>{document.body.classList.toggle('compact');localStorage.setItem('fs-compact',document.body.classList.contains('compact')?'1':'0');$('#density').textContent=document.body.classList.contains('compact')?'舒展视图':'紧凑视图'});
if(localStorage.getItem('fs-theme')==='light'){document.body.classList.add('light');$('#theme').textContent='深色'}
if(localStorage.getItem('fs-compact')==='1'){document.body.classList.add('compact');$('#density').textContent='舒展视图'}
window.addEventListener('beforeunload',event=>{if(draftVersion!==savedVersion){event.preventDefault();event.returnValue=''}});
window.addEventListener('keydown',event=>{if((event.ctrlKey||event.metaKey)&&event.key==='s'){event.preventDefault();persistDraft().then(()=>toast('已保存')).catch(handleError)}});
refresh(true);setInterval(()=>refresh(),3000);
setInterval(()=>{if(view==='assistant')Assistant.poll()},1200);
setInterval(()=>{if(view==='logs'&&logAutoRefresh)pollLogs(false)},2000);
setInterval(()=>{if(view==='upscale')pollUpscale(false)},3000);
setInterval(()=>{if(view==='lut')pollLut(false)},2000);


let logSelectedFile='',logLines=300,logAutoRefresh=true,logBusy=false;
function renderLogs(){
  $('#content').innerHTML=heading()+`<div class="log-panel">
    <div id="log-cards" class="log-cards"></div>
    <div class="log-toolbar">
      <label>日志文件 <select id="log-file-select"></select></label>
      <label>显示行数 <select id="log-lines-select">${[['100','最后 100 行'],['300','最后 300 行'],['800','最后 800 行'],['2000','最后 2000 行']].map(([v,t])=>`<option value="${v}" ${String(logLines)===v?'selected':''}>${t}</option>`).join('')}</select></label>
      <label class="log-check"><input id="log-auto" type="checkbox" ${logAutoRefresh?'checked':''}> 自动刷新 (2s)</label>
      <button id="log-refresh-btn" class="secondary">立即刷新</button>
      <button id="log-clear-btn" class="secondary">清空当前日志</button>
      <span id="log-meta" class="muted"></span>
    </div>
    <pre id="log-console" class="log-console">正在加载显卡推理日志…</pre>
  </div>`;
  $('#log-file-select').onchange=e=>{logSelectedFile=e.target.value;pollLogs(true)};
  $('#log-lines-select').onchange=e=>{logLines=Number(e.target.value)||300;pollLogs(true)};
  $('#log-auto').onchange=e=>{logAutoRefresh=e.target.checked};
  $('#log-refresh-btn').onclick=()=>pollLogs(true);
  $('#log-clear-btn').onclick=async()=>{
    if(!logSelectedFile)return;
    try{await api('/api/engines/logs/clear',{method:'POST',body:JSON.stringify({file:logSelectedFile})});toast('已清空日志');pollLogs(true)}catch(err){handleError(err)}
  };
  pollLogs(true);
}
async function pollLogs(forceScroll){
  if(logBusy||view!=='logs')return;
  logBusy=true;
  try{
    const qs=new URLSearchParams({lines:String(logLines)});
    if(logSelectedFile)qs.set('file',logSelectedFile);
    const data=await api('/api/engines/logs?'+qs.toString());
    if(view!=='logs')return;
    const cardsEl=$('#log-cards');
    if(cardsEl){
      cardsEl.innerHTML=(data.cards||[]).map(c=>{
        const cls=c.engine?(c.busy?'running':'ready'):'idle';
        const stTxt=c.engine?(c.busy?'推理中':'已就绪'):'空闲';
        return `<div class="log-card-badge ${cls}"><b>${E(c.label)}</b> <span class="muted">(${E(c.pci)})</span> · ${E(c.engine_label||'空闲')} <span class="log-pill">${stTxt}</span></div>`;
      }).join('');
    }
    const selEl=$('#log-file-select');
    if(selEl){
      const files=data.files||[];
      logSelectedFile=data.selected||'';
      selEl.innerHTML=files.length?files.map(f=>`<option value="${E(f.name)}" ${f.name===logSelectedFile?'selected':''}>${E(f.label)} (${(f.size/1024).toFixed(1)} KB)</option>`).join(''):'<option value="">暂无日志文件（发起一次生图或视频后自动产生）</option>';
    }
    const pre=$('#log-console');
    if(pre){
      const nearBottom=(pre.scrollHeight-pre.scrollTop-pre.clientHeight)<60;
      pre.textContent=data.content||(data.files?.length?'（当前日志文件为空）':'暂无显卡引擎日志。发起一次本地生图（Qwen-Image）或生视频（MiniMax-H3）后，这里会实时显示每一步推理进度与耗时。');
      if(forceScroll||nearBottom)pre.scrollTop=pre.scrollHeight;
    }
    const metaEl=$('#log-meta');
    if(metaEl)metaEl.textContent=data.selected?`共 ${data.total_lines} 行 · 更新于 ${new Date().toLocaleTimeString('zh-CN',{hour12:false})}`:'';
  }catch(err){
    const pre=$('#log-console');
    if(pre&&!pre.textContent)pre.textContent='日志加载失败：'+err.message;
  }finally{logBusy=false}
}


let upSelected=new Set(),upAllWs=false,upRes='1080p',upCard='card0',upBatch=5,upColorFix=true,upFaceRestore=true,upBusy=false,upAssetsCache=[];
function renderUpscale(){
  $('#content').innerHTML=heading()+`<div class="upscale-layout">
    <section class="upscale-left">
      <div class="upscale-sec-head">
        <h3>选择视频资产 <small id="up-sel-count" class="muted"></small></h3>
        <div class="upscale-head-actions">
          <label class="log-check"><input id="up-all-ws" type="checkbox" ${upAllWs?'checked':''}> 全部工作空间</label>
          <button id="up-sel-all" class="quiet">全选</button>
          <button id="up-sel-clear" class="quiet">清空</button>
        </div>
      </div>
      <div id="up-asset-list" class="up-asset-list">正在加载视频资产…</div>
    </section>
    <section class="upscale-right">
      <div class="upscale-config">
        <h3>超分参数（SeedVR2-3B · Gaudi2 C++）</h3>
        <div class="generation-settings">
          <label>目标分辨率<select id="up-res">${[['1080p','1080p（短边 1080 · 1920×1080）'],['2k','2K（短边 1440 · 2560×1440）'],['4k','4K（短边 2160 · 3840×2160）'],['face_only','仅人脸精修（不改分辨率 · Gaudi2 HPU 极速）']].map(([v,t])=>`<option value="${v}" ${upRes===v?'selected':''}>${t}</option>`).join('')}</select></label>
          <label>推理显卡<select id="up-card">${[['card0','卡 0（0000:02:00.0）'],['card1','卡 1（0000:03:00.0）']].map(([v,t])=>`<option value="${v}" ${upCard===v?'selected':''}>${t}</option>`).join('')}</select></label>
          <label>批处理帧数<select id="up-batch">${[['5','5 帧 / 批（推荐 · 速度快）'],['1','1 帧 / 批（极低显存）']].map(([v,t])=>`<option value="${v}" ${String(upBatch)===v?'selected':''}>${t}</option>`).join('')}</select></label>
          <label>色彩校准<select id="up-cf">${[['1','开启 AdaIN 色彩还原（推荐）'],['0','关闭色彩校准']].map(([v,t])=>`<option value="${v}" ${(upColorFix?'1':'0')===v?'selected':''}>${t}</option>`).join('')}</select></label><label>人脸高清精修<select id="up-fr">${[['1','开启 GFPGAN v1.4（Gaudi2 HPU 极速 · 全身小脸变清晰）'],['0','关闭人脸精修']].map(([v,t])=>`<option value="${v}" ${(upFaceRestore?'1':'0')===v?'selected':''}>${t}</option>`).join('')}</select></label>
        </div>
        <div class="upscale-actions">
          <span class="muted">启动超分前会自动释放所选显卡的生图/H3 显存；另一张卡可同时正常使用，两张卡也可并行跑超分。</span>
          <button id="up-start-btn" class="primary">开始超分 ↗</button>
        </div>
      </div>
      <div class="upscale-jobs-wrap">
        <div class="upscale-sec-head">
          <h3>超分任务与成片</h3>
          <div class="upscale-head-actions">
            <button id="up-clear-history" class="quiet">清除历史</button>
            <button id="up-open-logs" class="quiet">查看实时显卡日志 →</button>
          </div>
        </div>
        <div id="up-job-list" class="up-job-list"></div>
      </div>
    </section>
  </div>`;
  $('#up-all-ws').onchange=e=>{upAllWs=e.target.checked;pollUpscale(true)};
  $('#up-sel-all').onclick=()=>{upAssetsCache.forEach(a=>upSelected.add(a.id));renderUpAssets(upAssetsCache)};
  $('#up-sel-clear').onclick=()=>{upSelected.clear();renderUpAssets(upAssetsCache)};
  $('#up-res').onchange=e=>{upRes=e.target.value};
  $('#up-card').onchange=e=>{upCard=e.target.value};
  $('#up-batch').onchange=e=>{upBatch=Number(e.target.value)||5};
  $('#up-cf').onchange=e=>{upColorFix=e.target.value==='1'};
  $('#up-fr').onchange=e=>{upFaceRestore=e.target.value==='1'};
  $('#up-open-logs').onclick=()=>{logSelectedFile=upCard+'_seedvr2.log';switchView('logs')};
  $('#up-clear-history').onclick=async()=>{
    if(!confirm('确认清除所有已结束/失败/取消的超分历史记录？（不会影响正在运行或排队的任务，已生成的 MP4 文件保留在磁盘）'))return;
    const r=await api('/api/upscale/jobs/clear',{method:'POST',body:JSON.stringify({delete_files:false})});
    toast(`已清除 ${r.removed||0} 条历史超分记录`);
    pollUpscale(false);
  };
  $('#up-start-btn').onclick=async()=>{
    const ids=[...upSelected];
    if(!ids.length){toast('请先在左侧勾选至少一个视频资产');return}
    try{
      $('#up-start-btn').disabled=true;
      const r=await api('/api/upscale/jobs',{method:'POST',body:JSON.stringify({media_ids:ids,target_res:upRes,batch:upBatch,gpu_card:upCard,color_fix:upColorFix,face_restore:upFaceRestore})});
      toast(`已提交 ${r.jobs.length} 条 ${upRes.toUpperCase()} 超分任务到 ${upCard==='card0'?'卡 0':'卡 1'}`);
      upSelected.clear();
      pollUpscale(true);
    }catch(err){handleError(err)}finally{if($('#up-start-btn'))$('#up-start-btn').disabled=false}
  };
  pollUpscale(true);
}
function renderUpAssets(assets){
  const el=$('#up-asset-list');if(!el)return;
  const cnt=$('#up-sel-count');if(cnt)cnt.textContent=`已选 ${upSelected.size} / ${assets.length}`;
  if(!assets.length){el.innerHTML='<div class="muted" style="padding:18px">当前工作空间暂无已生成的视频资产。可勾选上方「全部工作空间」或先在分镜页生成视频。</div>';return}
  el.innerHTML=assets.map(a=>{
    const chk=upSelected.has(a.id);
    return `<label class="up-asset-card ${chk?'selected':''}">
      <input type="checkbox" data-up-mid="${E(a.id)}" ${chk?'checked':''}>
      <video src="${E(a.url)}" muted preload="metadata"></video>
      <div class="up-asset-meta">
        <b>${E(a.name)}</b>
        <small class="muted">${upAllWs&&a.ws_name?E(a.ws_name)+' · ':''}${date(a.created)}</small>
        <code class="up-path" title="${E(a.file_path)}">${E(a.file_path)}</code>
      </div>
    </label>`;
  }).join('');
  $$('[data-up-mid]',el).forEach(cb=>cb.onchange=()=>{
    if(cb.checked)upSelected.add(cb.dataset.upMid);else upSelected.delete(cb.dataset.upMid);
    renderUpAssets(upAssetsCache);
  });
}
async function pollUpscale(refreshAssets){
  if(upBusy||view!=='upscale')return;
  upBusy=true;
  try{
    const qs=new URLSearchParams({workspace,all_workspaces:upAllWs?'1':'0'});
    const data=await api('/api/upscale/state?'+qs.toString());
    if(view!=='upscale')return;
    if(refreshAssets||!upAssetsCache.length){
      upAssetsCache=data.assets||[];
      renderUpAssets(upAssetsCache);
    }
    const jl=$('#up-job-list');
    if(jl){
      const jobs=data.jobs||[];
      if(!jobs.length){jl.innerHTML='<div class="muted" style="padding:12px">暂无超分任务。在左侧勾选视频资产并点击「开始超分」。</div>';return}
      const stMap={queued:'排队中',running:'超分中',completed:'已完成',failed:'失败',cancelled:'已取消',interrupted:'已中断'};
      jl.innerHTML=jobs.map(j=>{
        const szMB=j.output_bytes?(j.output_bytes/1048576).toFixed(1)+' MB':'';
        return `<div class="up-job-card status-${E(j.status)}">
          <div class="up-job-top">
            <div><b>${E(j.item_name)}</b> <span class="log-pill">${E(j.in_size)} → ${E(j.out_size)}</span> <span class="log-pill">${j.gpu_card==='card0'?'卡 0':'卡 1'}</span></div>
            <span class="up-status-tag">${E(stMap[j.status]||j.status)}</span>
          </div>
          <div class="up-job-prog muted">${E(j.progress||'')}${j.error?' · '+E(j.error):''}</div>
          <div class="up-job-path"><span>输出位置：</span><code>${E(j.output_path)}</code>${szMB?` <span class="muted">(${szMB})</span>`:''} <button class="quiet" data-copy-path="${E(j.output_path)}">复制路径</button></div>
          <div class="up-job-btns">
            ${j.status==='completed'?`<button class="primary" data-play-url="/api/upscale/media/${E(j.id)}" data-play-title="${E(j.item_name)} (${E(j.out_size)})">在页内播放 ▶</button><a class="secondary" href="/api/upscale/media/${E(j.id)}?download=1">下载 MP4</a>`:''}
            ${['queued','running'].includes(j.status)?`<button class="danger" data-cancel-up="${E(j.id)}">中止任务</button>`:''}
            <button class="quiet" data-log-up="${E(j.log_file)}">看日志</button>
            ${!['queued','running'].includes(j.status)?`<button class="quiet" data-del-up="${E(j.id)}">删除</button>`:''}
          </div>
        </div>`;
      }).join('');
      $$('[data-copy-path]',jl).forEach(b=>b.onclick=()=>{navigator.clipboard?.writeText(b.dataset.copyPath);toast('已复制文件路径')});
      $$('[data-play-url]',jl).forEach(b=>b.onclick=()=>openVideoModal(b.dataset.playTitle,b.dataset.playUrl));
      $$('[data-cancel-up]',jl).forEach(b=>b.onclick=async()=>{await api('/api/upscale/jobs/'+b.dataset.cancelUp+'/cancel',{method:'POST'});toast('已发送中止指令');pollUpscale(false)});
      $$('[data-log-up]',jl).forEach(b=>b.onclick=()=>{logSelectedFile=b.dataset.logUp;switchView('logs')});
      $$('[data-del-up]',jl).forEach(b=>b.onclick=async()=>{
        if(!confirm('删除该条超分记录并同时删除对应输出视频文件？'))return;
        await api('/api/upscale/jobs/'+b.dataset.delUp+'?delete_file=true',{method:'DELETE'});
        toast('已删除超分记录');
        pollUpscale(false);
      });
    }
  }catch(err){console.error(err)}finally{upBusy=false}
}


let lutSelected=new Set(),lutAllWs=false,lutName='',lutStrength='0.75',lutBusy=false,lutAssetsCache=[],lutFilesCache=[];
function renderLut(){
  $('#content').innerHTML=heading()+`<div class="upscale-layout">
    <section class="upscale-left">
      <div class="upscale-sec-head">
        <h3>选择视频资产 <small id="lut-sel-count" class="muted"></small></h3>
        <div class="upscale-head-actions">
          <label class="log-check"><input id="lut-all-ws" type="checkbox" ${lutAllWs?'checked':''}> 全部工作空间</label>
          <button id="lut-sel-all" class="quiet">全选</button>
          <button id="lut-sel-clear" class="quiet">清空</button>
        </div>
      </div>
      <div id="lut-asset-list" class="up-asset-list">正在加载视频资产…</div>
    </section>
    <section class="upscale-right">
      <div class="upscale-config">
        <div class="upscale-sec-head">
          <h3>LUT 调色配置（3D LUT · CPU 秒级出片）</h3>
          <label class="secondary upload-button" style="padding:5px 10px;font-size:12px">上传 .cube LUT<input id="lut-upload-input" type="file" accept=".cube" hidden></label>
        </div>
        <div class="generation-settings">
          <label>选择 LUT 文件<select id="lut-file-select"></select></label>
          <label>混合强度<select id="lut-strength">${[['0.40','40%（轻度自然）'],['0.60','60%（柔和微单）'],['0.75','75%（推荐 · 去 AI 味）'],['0.85','85%（浓郁胶片）'],['1.00','100%（全强度）']].map(([v,t])=>`<option value="${v}" ${lutStrength===v?'selected':''}>${t}</option>`).join('')}</select></label>
        </div>
        <div class="upscale-actions">
          <span class="muted">不占 Gaudi2 显存，自动统一 48kHz 音画零漂移；如需超分，建议先在「视频超分」超分后再来此套 LUT。</span>
          <button id="lut-start-btn" class="primary">开始套用 LUT ↗</button>
        </div>
      </div>
      <div class="upscale-jobs-wrap">
        <div class="upscale-sec-head">
          <h3>调色任务与成片</h3>
          <button id="lut-clear-history" class="quiet">清除历史</button>
        </div>
        <div id="lut-job-list" class="up-job-list"></div>
      </div>
    </section>
  </div>`;
  $('#lut-all-ws').onchange=e=>{lutAllWs=e.target.checked;pollLut(true)};
  $('#lut-sel-all').onclick=()=>{lutAssetsCache.forEach(a=>lutSelected.add(a.id));renderLutAssets(lutAssetsCache)};
  $('#lut-sel-clear').onclick=()=>{lutSelected.clear();renderLutAssets(lutAssetsCache)};
  $('#lut-clear-history').onclick=async()=>{
    if(!confirm('确认清除所有已结束/失败的调色历史记录？（不会影响正在进行的任务，已生成的 MP4 文件保留在磁盘）'))return;
    const r=await api('/api/lut/jobs/clear',{method:'POST',body:JSON.stringify({delete_files:false})});
    toast(`已清除 ${r.removed||0} 条历史调色记录`);
    pollLut(false);
  };
  $('#lut-file-select').onchange=e=>{lutName=e.target.value};
  $('#lut-strength').onchange=e=>{lutStrength=e.target.value};
  $('#lut-upload-input').onchange=async e=>{
    const f=e.target.files?.[0];if(!f)return;
    const fd=new FormData();fd.append('file',f);
    try{
      const r=await fetch('/api/lut/upload',{method:'POST',body:fd}).then(x=>x.json());
      if(!r.ok)throw new Error(r.detail||'上传失败');
      lutName=r.name;toast('已上传 LUT：'+r.name);pollLut(true);
    }catch(err){handleError(err)}finally{e.target.value=''}
  };
  $('#lut-start-btn').onclick=async()=>{
    const ids=[...lutSelected];
    if(!ids.length){toast('请先在左侧勾选至少一个视频资产');return}
    if(!lutName){toast('请选择一个 LUT 文件');return}
    try{
      $('#lut-start-btn').disabled=true;
      const r=await api('/api/lut/jobs',{method:'POST',body:JSON.stringify({asset_ids:ids,lut_name:lutName,strength:Number(lutStrength)})});
      toast(`已提交 ${r.jobs.length} 条 LUT 调色任务`);
      lutSelected.clear();
      pollLut(true);
    }catch(err){handleError(err)}finally{if($('#lut-start-btn'))$('#lut-start-btn').disabled=false}
  };
  pollLut(true);
}
function renderLutAssets(assets){
  const el=$('#lut-asset-list');if(!el)return;
  const cnt=$('#lut-sel-count');if(cnt)cnt.textContent=`已选 ${lutSelected.size} / ${assets.length}`;
  if(!assets.length){el.innerHTML='<div class="muted" style="padding:18px">当前工作空间暂无视频资产。可勾选「全部工作空间」或先生成视频。</div>';return}
  el.innerHTML=assets.map(a=>{
    const chk=lutSelected.has(a.id);
    return `<label class="up-asset-card ${chk?'selected':''}">
      <input type="checkbox" data-lut-aid="${E(a.id)}" ${chk?'checked':''}>
      <video src="${E(a.url)}" muted preload="metadata"></video>
      <div class="up-asset-meta">
        <b>${E(a.name)}</b>
        <small class="muted">${(lutAllWs||a.source==='upscale')&&a.ws_name?E(a.ws_name)+' · ':''}${date(a.created)}</small>
        <code class="up-path" title="${E(a.file_path)}">${E(a.file_path)}</code>
      </div>
    </label>`;
  }).join('');
  $$('[data-lut-aid]',el).forEach(cb=>cb.onchange=()=>{
    if(cb.checked)lutSelected.add(cb.dataset.lutAid);else lutSelected.delete(cb.dataset.lutAid);
    renderLutAssets(lutAssetsCache);
  });
}
async function pollLut(refreshAssets){
  if(lutBusy||view!=='lut')return;
  lutBusy=true;
  try{
    const qs=new URLSearchParams({workspace,all_workspaces:lutAllWs?'1':'0'});
    const data=await api('/api/lut/state?'+qs.toString());
    if(view!=='lut')return;
    const sel=$('#lut-file-select');
    if(sel){
      lutFilesCache=data.luts||[];
      if(!lutName||!lutFilesCache.some(x=>x.name===lutName))lutName=lutFilesCache[0]?.name||'';
      sel.innerHTML=lutFilesCache.length?lutFilesCache.map(l=>`<option value="${E(l.name)}" ${l.name===lutName?'selected':''}>${E(l.label)}</option>`).join(''):'<option value="">暂无 .cube 文件</option>';
    }
    if(refreshAssets||!lutAssetsCache.length){
      lutAssetsCache=data.assets||[];
      renderLutAssets(lutAssetsCache);
    }
    const jl=$('#lut-job-list');
    if(jl){
      const jobs=data.jobs||[];
      if(!jobs.length){jl.innerHTML='<div class="muted" style="padding:12px">暂无调色记录。在左侧勾选视频资产并点击「开始套用 LUT」。</div>';return}
      const stMap={queued:'排队中',running:'调色中',completed:'已完成',failed:'失败',interrupted:'已中断'};
      jl.innerHTML=jobs.map(j=>{
        const szMB=j.output_bytes?(j.output_bytes/1048576).toFixed(1)+' MB':'';
        return `<div class="up-job-card status-${E(j.status)}">
          <div class="up-job-top">
            <div><b>${E(j.item_name)}</b> <span class="log-pill">${E(j.lut_label)}</span> <span class="log-pill">${Math.round((j.strength||0.75)*100)}%</span></div>
            <span class="up-status-tag">${E(stMap[j.status]||j.status)}</span>
          </div>
          <div class="up-job-prog muted">${E(j.progress||'')}${j.error?' · '+E(j.error):''}</div>
          <div class="up-job-path"><span>输出位置：</span><code>${E(j.output_path)}</code>${szMB?` <span class="muted">(${szMB})</span>`:''} <button class="quiet" data-copy-path="${E(j.output_path)}">复制路径</button></div>
          <div class="up-job-btns">
            ${j.status==='completed'?`<button class="primary" data-play-url="/api/lut/media/${E(j.id)}" data-play-title="${E(j.item_name)} · ${E(j.lut_label)}">在页内播放 ▶</button><a class="secondary" href="/api/lut/media/${E(j.id)}?download=1">下载 MP4</a>`:''}
            ${!['queued','running'].includes(j.status)?`<button class="quiet" data-del-lut="${E(j.id)}">删除</button>`:''}
          </div>
        </div>`;
      }).join('');
      $$('[data-copy-path]',jl).forEach(b=>b.onclick=()=>{navigator.clipboard?.writeText(b.dataset.copyPath);toast('已复制文件路径')});
      $$('[data-play-url]',jl).forEach(b=>b.onclick=()=>openVideoModal(b.dataset.playTitle,b.dataset.playUrl));
      $$('[data-del-lut]',jl).forEach(b=>b.onclick=async()=>{
        if(!confirm('删除该条调色记录并同时删除对应输出视频文件？'))return;
        await api('/api/lut/jobs/'+b.dataset.delLut+'?delete_file=true',{method:'DELETE'});
        toast('已删除调色记录');
        pollLut(false);
      });
    }
  }catch(err){console.error(err)}finally{lutBusy=false}
}

function openVideoModal(title, url){
  const dlg=$('#preview-dialog');if(!dlg)return;
  $('#preview-title').textContent=title||'视频预览';
  $('#preview-body').innerHTML=`<video src="${E(url)}" controls autoplay playsinline style="width:100%;max-height:76vh;border-radius:10px;background:#000"></video>`;
  dlg.showModal();
}
