'use strict';
const Assistant=(()=>{
  const effortNames={none:'关闭思考',low:'轻量',medium:'标准',high:'深入',xhigh:'更深入',max:'最高'};
  const effortHelp={none:'直接回答，适合简单问答；该模型支持关闭思考。',low:'较快回应，适合日常聊天、简单修改和短问题。',medium:'兼顾速度和深度，日常使用推荐这一档。',high:'多花一些时间，适合剧本推敲、方案比较和复杂分析。',xhigh:'投入更多思考，适合难题与反复核对，等待通常更长。',max:'投入最多思考，适合最困难的任务，通常等待更久、用量更高。'};
  let models=[],chats=[],current=null,detail=null,wid='',loading=false,polling=false,sending=false,sequence=0;
  let templateInfo=null,templatePrefs={enabled:false,mode:'auto',duration:5,references:''},settingsSave=Promise.resolve();
  const draftKey=(id=current)=>'fs-chat-draft-'+wid+'-'+(id||'new');
  function visible(){return view==='assistant'&&workspace===wid}
  function modelInfo(id){return models.find(m=>m.id===id)}
  function preferred(){return models.find(m=>m.id==='gpt-6.1-sol')||models[0]}
  function currentModel(){return $('#chat-model')?.value||detail?.chat.model||preferred()?.id}
  function currentEffort(){return $('#chat-effort')?.value||detail?.chat.effort||'medium'}
  function format(text){
    return E(text).replace(/```[^\n]*\n([\s\S]*?)```/g,'<pre><code>$1</code></pre>').replace(/\*\*([^*\n]+)\*\*/g,'<strong>$1</strong>');
  }
  function remember(){const input=$('#chat-input');if(input)localStorage.setItem(draftKey(),input.value)}
  async function render(){
    if(wid!==workspace){wid=workspace;current=localStorage.getItem('fs-chat-current-'+wid)||null;detail=null}
    const revision=++sequence;loading=true;
    $('#content').innerHTML=heading('<button class="primary" data-chat-action="new">＋ 新对话</button>')+'<div class="assistant-loading"><span class="spinner"></span>正在连接云端助手…</div>';
    try{
      const [catalog,list,templates]=await Promise.all([api('/api/assistant/models'),api('/api/chats?workspace='+encodeURIComponent(wid)),api('/api/assistant/h3-template')]);
      if(!visible()||revision!==sequence)return;
      models=catalog.models;chats=list;templateInfo=templates;
      if(current&&!chats.some(c=>c.id===current))current=null;
      detail=current?await api('/api/chats/'+current):null;
      if(!visible()||revision!==sequence)return;
      paint();
    }catch(error){if(visible()&&revision===sequence)$('#content').innerHTML=heading()+'<div class="empty-panel"><h2>暂时无法连接助手</h2><p>'+E(error.message)+'</p><button class="primary" data-chat-action="reload">重新连接</button></div>'}
    finally{if(revision===sequence)loading=false}
  }
  function paint(){
    $('#content').innerHTML=heading('<button class="primary" data-chat-action="new">＋ 新对话</button>')+'<div class="assistant-layout"><aside class="chat-history"><div class="chat-history-heading">对话记录 <span class="muted">保存在当前工作空间</span></div><div id="chat-list"></div></aside><section class="assistant-room"><div id="chat-toolbar"></div><div id="chat-messages" class="chat-messages" role="log" aria-label="对话内容" aria-live="polite"></div><form id="chat-form" class="chat-composer"><textarea id="chat-input" aria-label="发送给AI助手的消息" placeholder="输入消息，或粘贴你想讨论的剧本、提示词……" maxlength="60000" rows="3"></textarea><div class="chat-composer-bottom"><span>Enter 发送 · Shift + Enter 换行</span><button id="chat-send" class="primary" type="submit">发送 ↑</button></div></form></section></div>';
    paintList();paintToolbar();paintMessages(true);$('#chat-input').value=localStorage.getItem(draftKey())||'';
  }
  function paintList(){
    const root=$('#chat-list');if(!root)return;
    const markup=chats.length?chats.map(c=>`<button class="chat-history-item ${c.id===current?'selected':''}" data-chat-action="select" data-id="${c.id}"><span>${E(c.title)}</span><small>${E(modelInfo(c.model)?.name||c.model)} · ${date(c.updated)}</small></button>`).join(''):'<div class="small-empty">开始聊天后，会自动保存在这里。</div>';
    if(root._markup!==markup){root._markup=markup;root.innerHTML=markup}
  }
  function paintToolbar(){
    const p=modelInfo(detail?.chat.model)||preferred();if(!p)return;
    $('#chat-toolbar').innerHTML=`<div class="chat-controls"><label>GPT 模型<select id="chat-model">${models.map(m=>`<option value="${m.id}" ${m.id===p.id?'selected':''}>${E(m.name)}</option>`).join('')}</select></label><label>思考强度<select id="chat-effort"></select></label><button class="quiet" type="button" data-chat-action="refresh-models" title="重新获取云端可用模型">刷新模型</button></div><div id="chat-model-help" class="chat-model-help"></div>`;
    paintEfforts(detail?.chat.effort||p.default_effort);updateHelp();
    try{templatePrefs=detail?.chat.h3_template||JSON.parse(localStorage.getItem('fs-chat-h3-new-'+wid)||'null')||{enabled:false,mode:'auto',duration:5,references:''}}catch{templatePrefs={enabled:false,mode:'auto',duration:5,references:''}}
    paintTemplate();
  }
  function currentTemplate(){
    if(!$('#chat-h3-enabled'))return {...templatePrefs};
    return {enabled:$('#chat-h3-enabled').checked,mode:$('#chat-h3-mode').value,duration:Number($('#chat-h3-duration').value),references:$('#chat-h3-references').value};
  }
  function paintTemplate(){
    if(!templateInfo)return;
    const s=templatePrefs;
    const root=document.createElement('div');root.id='chat-h3-controls';root.className='chat-h3-controls';
    root.innerHTML=`<label class="chat-h3-toggle"><input id="chat-h3-enabled" type="checkbox" role="switch" aria-label="启用 H3 官方提示词模板" ${s.enabled?'checked':''}><span>启用 H3 官方提示词模板</span><small id="chat-h3-status">${s.enabled?'已启用':'未启用'}</small></label><div id="chat-h3-body" ${s.enabled?'':'hidden'}><div class="chat-h3-options"><label>生成方式<select id="chat-h3-mode">${Object.entries(templateInfo.modes).map(([key,name])=>`<option value="${key}" ${(s.mode||'auto')===key?'selected':''}>${E(name)}</option>`).join('')}</select></label><label>默认时长（秒）<input id="chat-h3-duration" type="number" min="4" max="15" step="1" value="${s.duration||5}"></label></div><label class="chat-h3-reference-label">参考素材说明（可选）<textarea id="chat-h3-references" rows="2" maxlength="12000" placeholder="例如：Picture 1 是角色，Picture 2 是场景。编号顺序与分镜中保持一致。">${E(s.references||'')}</textarea></label><p class="chat-h3-note">助手按官方结构编写英文提示词，中文对白与画面文字保留原文。这里只提供素材说明，不会自动上传图片或改写分镜。</p></div><details class="chat-h3-preview"><summary>模板结构与官方来源</summary><p>${E(templateInfo.note)}</p><div class="chat-h3-schemas"><div><b>文字 / 首尾帧</b><pre>${E(templateInfo.base_fields.map(f=>f+': ...').join('\n'))}</pre></div><div><b>多参考</b><pre>${E(templateInfo.reference_fields.map(f=>f+': ...').join('\n'))}</pre></div></div><div class="chat-h3-sources">${templateInfo.sources.map(source=>`<a href="${E(source.url)}" target="_blank" rel="noopener noreferrer">${E(source.name)} ↗</a>`).join('')}</div></details>`;
    $('#chat-h3-controls')?.remove();$('#chat-toolbar').append(root);syncTemplateSwitch();
  }
  function syncTemplateSwitch(){
    const enabled=$('#chat-h3-enabled').checked;
    $('#chat-h3-body').hidden=!enabled;$('#chat-h3-status').textContent=enabled?'已启用':'未启用';
    $('.assistant-room').classList.toggle('with-h3',enabled);
  }
  function templateBadge(m){
    return m.h3_template?.enabled?' · H3 '+(templateInfo?.modes[m.h3_template.mode]||'模板'):'';
  }
  function paintEfforts(selected){
    const p=modelInfo(currentModel());if(!p)return;const values=p.efforts.length?p.efforts:['none'];
    $('#chat-effort').innerHTML=values.map(e=>`<option value="${e}" ${(values.includes(selected)?selected:p.default_effort)===e?'selected':''}>${p.efforts.length?E(effortNames[e])+(e==='medium'?' · 推荐':''):'无需设置'}</option>`).join('');
    $('#chat-effort').disabled=!p.efforts.length;
  }
  function updateHelp(){
    const p=modelInfo(currentModel()),effort=currentEffort();if(!p)return;
    $('#chat-model-help').textContent=p.description+'。'+(p.efforts.length?effortHelp[effort]:'此模型不提供思考强度参数。');
  }
  function active(){return detail?.messages.some(m=>['queued','running'].includes(m.status))}
  function paintMessages(force=false){
    const root=$('#chat-messages');if(!root)return;
    const messages=detail?.messages||[],signature=JSON.stringify(messages);
    if(!force&&root.dataset.signature===signature)return;
    const bottom=force||root.scrollHeight-root.scrollTop-root.clientHeight<100,oldTop=root.scrollTop;
    root.dataset.signature=signature;
    root.innerHTML=messages.length?messages.map(m=>`<article class="chat-message ${m.role==='user'?'from-user':'from-assistant'}"><div class="chat-message-meta"><span>${m.role==='user'?'你':E(modelInfo(m.model)?.name||m.model)}</span>${m.role==='assistant'?`<small>${E(effortNames[m.effort]||m.effort)}${E(templateBadge(m))}${['queued','running'].includes(m.status)?' · 正在回复':''}</small>`:''}<button type="button" class="text-link" data-chat-action="copy" data-id="${m.id}" ${!m.content?'disabled':''}>复制</button></div><div class="chat-prose">${m.content?format(m.content):['queued','running'].includes(m.status)?'<span class="chat-thinking"><span class="spinner"></span>正在思考你的问题…</span>':''}</div>${m.error?`<div class="chat-error">${E(m.error)}${m.id===messages.at(-1)?.id?'<button class="text-link" type="button" data-chat-action="retry">重试这条回复</button>':''}</div>`:''}</article>`).join(''):`<div class="chat-welcome"><div class="chat-welcome-mark">✧</div><h2>想聊些什么？</h2><p>讨论故事创意、推敲分镜、打磨提示词，<br>或者直接聊你关心的任何话题。</p><div class="chat-starters"><button type="button" data-chat-starter="我想讨论一个故事创意。">讨论故事创意 ↗</button><button type="button" data-chat-starter="请帮我分析和改进下面的提示词：\n">打磨提示词 ↗</button></div><small>默认 GPT-6.1 Sol · 标准思考，可随时切换</small></div>`;
    root.scrollTop=bottom?root.scrollHeight:oldTop;
    const button=$('#chat-send');if(button){button.disabled=!!active()||sending;button.textContent=active()?'正在回复…':'发送 ↑'}
  }
  async function select(id){
    if(sending)return;remember();const revision=++sequence;
    const result=id?await api('/api/chats/'+id):null;
    if(!visible()||revision!==sequence)return;
    current=id;detail=result;localStorage.setItem('fs-chat-current-'+wid,id||'');paint();$('#chat-input').focus();
  }
  async function poll(){
    if(!visible()||loading||polling||sending||!$('#chat-list'))return;polling=true;
    const id=current,workspaceAtStart=wid;
    try{
      const [list,result]=await Promise.all([api('/api/chats?workspace='+encodeURIComponent(wid)),id?api('/api/chats/'+id):Promise.resolve(null)]);
      if(!visible()||workspaceAtStart!==wid||id!==current)return;
      chats=list;detail=result;paintList();paintMessages();
    }catch(error){if(visible()){$('#chat-model-help').textContent='连接暂时中断，正在重连；消息草稿保留在这里。'}}
    finally{polling=false}
  }
  async function send(retry=false){
    if(sending||active())return;
    const input=$('#chat-input'),content=input.value;if(!retry&&!content.trim())return;
    const model=currentModel(),effort=currentEffort(),h3_template=currentTemplate(),oldKey=draftKey(),sendingWorkspace=wid;remember();sending=true;
    $('#chat-send').disabled=true;
    try{
      let id=current;
      await settingsSave.catch(()=>{});
      if(!id){const chat=await api('/api/chats',{method:'POST',body:JSON.stringify({workspace:sendingWorkspace,model,effort,h3_template})});id=chat.id;if(wid===sendingWorkspace)current=id;localStorage.setItem('fs-chat-current-'+sendingWorkspace,id);localStorage.removeItem('fs-chat-h3-new-'+sendingWorkspace)}
      await api('/api/chats/'+id+'/messages',{method:'POST',body:JSON.stringify({content,model,effort,retry,h3_template})});
      if(!retry){input.value='';localStorage.removeItem(oldKey);localStorage.removeItem('fs-chat-draft-'+sendingWorkspace+'-'+id)}
      const [result,list]=await Promise.all([api('/api/chats/'+id),api('/api/chats?workspace='+encodeURIComponent(sendingWorkspace))]);
      if(visible()&&wid===sendingWorkspace&&current===id){detail=result;chats=list;paintList();paintMessages(true)}
    }catch(error){handleError(error);if(visible()&&wid===sendingWorkspace&&$('#chat-input'))$('#chat-input').value=content}
    finally{sending=false;if(visible()&&$('#chat-send')){$('#chat-send').disabled=!!active();$('#chat-send').textContent=active()?'正在回复…':'发送 ↑'}}
  }
  async function settingChanged(modelChanged){
    if(modelChanged)paintEfforts(currentEffort());updateHelp();
    if($('#chat-h3-enabled'))syncTemplateSwitch();
    templatePrefs=currentTemplate();const id=current,workspaceAtStart=wid;
    const body={model:currentModel(),effort:currentEffort(),h3_template:templatePrefs};
    if(!id){localStorage.setItem('fs-chat-h3-new-'+wid,JSON.stringify(templatePrefs));return}
    const request=settingsSave.catch(()=>{}).then(()=>api('/api/chats/'+id,{method:'PUT',body:JSON.stringify(body)}));settingsSave=request;
    const result=await request;if(detail&&current===id&&wid===workspaceAtStart)detail.chat=result;
  }
  document.addEventListener('input',e=>{if(e.target.id==='chat-input')remember()});
  document.addEventListener('keydown',e=>{if(e.target.id==='chat-input'&&e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send().catch(handleError)}});
  document.addEventListener('submit',e=>{if(e.target.id==='chat-form'){e.preventDefault();send().catch(handleError)}});
  document.addEventListener('change',e=>{if(['chat-model','chat-effort','chat-h3-enabled','chat-h3-mode','chat-h3-duration','chat-h3-references'].includes(e.target.id))settingChanged(e.target.id==='chat-model').catch(handleError)});
  document.addEventListener('click',async e=>{
    const starter=e.target.closest('[data-chat-starter]');if(starter){$('#chat-input').value=starter.dataset.chatStarter;remember();$('#chat-input').focus();return}
    const b=e.target.closest('[data-chat-action]');if(!b)return;
    try{
      const action=b.dataset.chatAction;
      if(action==='new')await select(null);
      if(action==='select')await select(b.dataset.id);
      if(action==='retry')await send(true);
      if(action==='reload')await render();
      if(action==='refresh-models'){
        b.disabled=true;const catalog=await api('/api/assistant/models?refresh=true');models=catalog.models;
        if(detail)detail.chat.model=currentModel();paintToolbar();toast('云端模型列表已刷新');
      }
      if(action==='copy'){
        const text=detail.messages.find(m=>m.id===b.dataset.id)?.content||'';
        if(navigator.clipboard&&window.isSecureContext)await navigator.clipboard.writeText(text);
        else{const t=document.createElement('textarea');t.value=text;document.body.append(t);t.select();document.execCommand('copy');t.remove()}
        toast('已复制消息');
      }
    }catch(error){handleError(error);b.disabled=false}
  });
  return {render,poll};
})();
