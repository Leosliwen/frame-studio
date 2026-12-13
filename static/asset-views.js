'use strict';
const assetViewNames={character:[['front','正面'],['side','侧面'],['back','背面']],scene:[['south_north','南朝北'],['north_south','北朝南']]};
function multiViewEnabled(){return !!(draft&&assetViewNames[draft.kind]&&draft.settings.multi_view)}
function sceneBriefFields(s){return `<div class="scene-brief"><label for="scene-brief">场景整体描述<textarea id="scene-brief" maxlength="6000" placeholder="例如：一个现代咖啡馆，整体明亮风格。">${E(s.scene_brief||'')}</textarea></label><div class="scene-ai-toolbar"><button class="secondary" id="scene-details-button" data-action="scene-details">✧ AI 生成四面细节</button><small>云端 GPT-6.1</small></div><p class="view-note">AI 会规划同一空间的四面并填入下方，也可以全部手动填写。生成后仍可修改；图片提示词保留原文。</p><div id="scene-ai-status" role="status"></div></div>`}
function sceneWallFields(s){
  const walls=s.scene_walls||{};
  return sceneBriefFields(s)+`<div class="scene-walls">${[['north','北面'],['east','东面'],['south','南面'],['west','西面']].map(([key,label])=>`<label>${label}描述<textarea data-scene-wall="${key}" aria-label="${label}描述" maxlength="12000" placeholder="描述这一面的墙面、门窗、家具，以及沿墙的位置关系……">${E(walls[key]||'')}</textarea></label>`).join('')}</div><p class="view-note">双向视图优先使用整体描述与四面描述；整体描述留空则沿用图片提示词。南朝北：左西、正北、右东。北朝南：左东、正南、右西。<br>单张模式只发送下方的图片提示词原文。</p>`;
}
function assetViewFields(){
  if(!assetViewNames[draft.kind])return '';
  const scene=draft.kind==='scene',s=draft.settings;
  const selector=`<label>图片生成方式<select id="asset-view-mode">${options([['single','单张图片 · 提示词原文直传'],['multi',scene?'场景双向视图 · 覆盖四面':'角色三视图 · 正面 / 侧面 / 背面']],s.multi_view?'multi':'single')}</select></label>`;
  const note=s.multi_view?`<p class="view-note">${scene?'先生成南朝北基准图，再参考它生成北朝南视图。两张共享东西墙，按真实方位保持连续。':'先生成正面基准图，再分别参考正面生成侧面、背面。每张独立保存，也可单独重做。'}<br>多视角会附加公开的视角约束；原始描述保留。每个视角分别调用一次图片模型。</p>`:'';
  return `<div class="asset-view-config">${selector}${note}${scene?sceneWallFields(s):''}${s.multi_view?'<button class="text-link" data-action="view-prompts">查看本次各视角完整提示词 ↗</button><div id="view-prompt-preview"></div>':''}</div>`;
}
function updateAssetViews(){
  const root=$('#asset-views');if(!root||!multiViewEnabled()){if(root)root.innerHTML='';return}
  const names=assetViewNames[draft.kind],first=names[0][0];
  const all=state.media.filter(m=>m.target===draft.id&&m.metadata?.view);
  const bases=all.filter(m=>m.metadata.view===first&&m.metadata.baseline_usable!==false);
  const base=bases.find(m=>m.id===draft.settings.baseline_id)||bases[0];
  const busy=!!activeJob(draft.id),sig=JSON.stringify([all.map(m=>m.id),base?.id,busy]);
  if(root.dataset.signature===sig)return;root.dataset.signature=sig;
  root.innerHTML=`<div class="field-heading"><h3>${draft.kind==='character'?'角色三视图':'场景双向视图'}</h3><small>共用一张基准图</small></div>${bases.length?`<label class="baseline-picker">当前基准图<select id="asset-baseline">${bases.map(m=>`<option value="${m.id}" ${m.id===base?.id?'selected':''}>${E(m.name)} · ${date(m.created)}</option>`).join('')}</select></label>`:''}<div class="asset-view-grid ${draft.kind==='scene'?'two-views':''}">${names.map(([v,label])=>{
    const m=v===first?base:all.find(m=>m.metadata.view===v&&m.metadata.baseline===base?.id);
    return `<article class="asset-view-card"><div class="view-card-heading"><b>${E(label)}</b><small>${v===first?'基准图':'参考基准图'}</small></div>${m?`<button class="view-image" data-action="preview" data-id="${m.id}"><img src="${m.url}" alt="${E(m.name)}"></button>`:`<div class="view-placeholder">${base||v===first?'等待生成':'先生成基准图'}</div>`}<div class="view-card-actions"><button class="text-link" data-action="generate-view" data-view-key="${v}" data-baseline="${base?.id||''}" ${busy||(!base&&v!==first)?'disabled':''}>${m?'重做':'生成'}${E(label)}</button>${m?`<button class="text-link media-delete" data-action="delete-media" data-id="${m.id}">删除</button>`:''}</div>${m?`<a class="view-download" href="${m.url}?download=true">下载图片 ↓</a>`:''}</article>`
  }).join('')}</div><p class="view-note">新基准图会开启新一组视角，旧结果仍在下方保留。生成模型可能改变细节，请检查一致性后用于分镜。</p>`;
}
async function showViewPrompts(){
  await persistDraft();const data=await api('/api/items/'+draft.id+'/view-plan',{method:'POST',body:'{}'});
  $('#view-prompt-preview').innerHTML=(data.workflow?.steps||[]).map(s=>`<details class="view-prompt"><summary>${E(s.label)}完整提示词</summary><pre>${E(s.prompt)}</pre></details>`).join('');
}
function requestMediaDelete(id){
  const m=media(id);if(!m)return;
  deleteId=id;deleteKind='media';
  $('#confirm-dialog h2').textContent='删除这个文件？';
  $('#confirm-dialog p').textContent=`将永久删除“${m.name}”，并从项目参考图与采用结果中移除。生成参数记录保留。${m.kind==='video'?'已保存的尾帧会单独保留。':''}`;
  $('#confirm-dialog').showModal();
}

const sceneDetailAttempts=new Set(),sceneDetailApplying=new Set();
function sameSceneWalls(a={},b={}){return ['north','east','south','west'].every(k=>(a?.[k]||'')===(b?.[k]||''))}
function updateSceneDetails(){
  const root=$('#scene-ai-status'),button=$('#scene-details-button');if(!root||!button||draft?.kind!=='scene')return;
  const job=(state.scene_details||[]).find(j=>j.target===draft.id),busy=job&&['queued','running'].includes(job.status);
  button.disabled=!!busy||sceneDetailApplying.has(draft.id);button.textContent=busy?'四面细节生成中…':'✧ AI 生成四面细节';
  const canApply=job?.status==='ready';
  const markup=job?`<div class="scene-ai-message ${['failed','interrupted'].includes(job.status)?'error':''}">${busy?'<span class="spinner"></span>':''}${E(canApply?'四面草稿已生成。若你修改过内容，可选择采用草稿。':job.message)}</div>${canApply?`<details class="scene-ai-draft"><summary>查看 AI 四面草稿</summary>${[['north','北面'],['east','东面'],['south','南面'],['west','西面']].map(([k,label])=>`<p><b>${label}</b><br>${E(job.result[k])}</p>`).join('')}</details><button class="text-link" data-action="apply-scene-details" data-id="${job.id}" ${sceneDetailApplying.has(draft.id)?'disabled':''}>采用 AI 草稿，填入四面描述</button>`:''}`:'';
  if(root._markup!==markup){root._markup=markup;root.innerHTML=markup}
  if(canApply&&!sceneDetailAttempts.has(job.id)&&!sceneDetailApplying.has(draft.id)&&
      (draft.settings.scene_brief||'')===job.brief&&sameSceneWalls(draft.settings.scene_walls,job.previous_walls)){
    sceneDetailAttempts.add(job.id);applySceneDetails(job,false).catch(error=>{handleError(error);updateSceneDetails()});
  }
}
async function startSceneDetails(button){
  const iid=draft.id;if(!(draft.settings.scene_brief||'').trim())throw new Error('请先填写场景整体描述');
  button.disabled=true;
  try{await persistDraft();await api('/api/items/'+iid+'/scene-details',{method:'POST',body:'{}'});toast('已提交云端，完成后自动填入四面描述');await refresh();updateSceneDetails()}
  finally{if(draft?.id===iid)updateSceneDetails()}
}
async function applySceneDetails(job,force){
  if(draft?.id!==job.target||sceneDetailApplying.has(job.target))return;
  const iid=job.target;sceneDetailApplying.add(iid);updateSceneDetails();
  try{
    await persistDraft();if(draft?.id!==iid)return;
    if(!force&&((draft.settings.scene_brief||'')!==job.brief||!sameSceneWalls(draft.settings.scene_walls,job.previous_walls)))return;
    const before=structuredClone(draft.settings.scene_walls||{});
    const result=await api('/api/scene-details/'+job.id+'/apply',{method:'POST',body:JSON.stringify({force})});
    const item=state.items.find(i=>i.id===iid);if(item)item.settings=result.settings;
    job.status='applied';job.message='AI 四面细节已填入，可继续手动修改';
    if(draft?.id===iid){
      draft.settings.scene_ai_job=job.id;
      if(sameSceneWalls(draft.settings.scene_walls,before)){
        draft.settings.scene_walls=result.settings.scene_walls;
        $$('[data-scene-wall]').forEach(input=>input.value=draft.settings.scene_walls[input.dataset.sceneWall]||'');
        toast('东南西北四面描述已填入，可继续修改');
      }else toast('AI 草稿已保存；你正在输入的四面内容已保留');
    }
  }finally{sceneDetailApplying.delete(iid);if(draft?.id===iid)updateSceneDetails()}
}
