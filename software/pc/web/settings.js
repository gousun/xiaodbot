(() => {
 'use strict';
 const forms=new Map();let loading=false,loaded=false;
 const spec=(key,label,type='text',extra={})=>({key,label,type,...extra});
 const provider=spec('provider','语音提供方','select',{options:[['ark','火山方舟'],['mimo','小米 MiMo']]});
 const endpoint=spec('base_url','服务地址（Base URL）','url');
 const model=spec('model','模型名称');
 const key=spec('api_key','API Key','password',{help:'密钥不回显；留空保留。更换地址或提供方时请填写新密钥。'});
 const sections=[
  {group:'llm',title:'主对话 API',target:'settings-api-forms',fields:[endpoint,model,key,
   spec('temperature','回答随机性','number',{min:0,max:2,step:.1}),spec('thinking','思考模式','select',{options:[['disabled','关闭'],['enabled','开启（接口需支持）']]})]},
  {group:'asr',title:'语音识别 ASR',target:'settings-api-forms',fields:[provider,endpoint,model,key]},
  {group:'tts',title:'语音合成 TTS',target:'settings-api-forms',fields:[provider,endpoint,model,key,spec('voice','音色标识')]},
  {group:'interaction',title:'对话与收音参数',target:'settings-behavior',fields:[
   spec('enabled','连续对话','checkbox'),spec('idle_timeout_seconds','无对话自动退出（秒）','number',{min:30,max:1800,step:1,help:'默认120秒；回答或连续任务执行期间暂停计时。'}),
   spec('vad_threshold','人声检测阈值','number',{min:0,max:1,step:.05,help:'越低越容易判定为人声。'}),
   spec('vad_silence_ms','停顿判断时长（毫秒）','number',{min:100,max:3000,step:100}),
   spec('smart_turn_candidate_ms','智能句尾候选（毫秒）','number',{min:100,max:3000,step:100}),
   spec('long_silence_ms','长停顿结束收音（毫秒）','number',{min:500,max:8000,step:100}),
   spec('min_speech_ms','最短有效人声（毫秒）','number',{min:32,max:3000,step:1}),
   spec('max_duration_ms','单次最长收音（毫秒）','number',{min:1000,max:20000,step:1000})]},
  {group:'web_search',title:'联网查询',target:'settings-context-forms',fields:[spec('enabled','允许联网搜索','checkbox'),spec('count','返回结果数','number',{min:1,max:5,step:1}),spec('timeout','搜索超时（秒）','number',{min:.2,max:15,step:.1})]},
  {group:'local_context',title:'城市与时间',target:'settings-context-forms',fields:[spec('city','城市','text',{help:'留空表示不指定城市。'}),spec('timezone','时区','text',{help:'例如 Asia/Shanghai。'}),spec('network_location_enabled','允许通过网络查询城市','checkbox')]}
 ];
 const errors={new_destination_key_required:'更换服务地址或提供方时，需要填写对应的新 API Key。',invalid_url:'服务地址需为 HTTPS，或本机／局域网 HTTP 地址。',invalid_number:'参数超出可设置范围。',invalid_timezone:'请输入有效时区，例如 Asia/Shanghai。',invalid_text:'文本或密钥格式不正确。',required_field:'请填写必填项。'};
 function pending(value){
  document.getElementById('settings-restart-state').textContent=value?'有已保存设置待重启生效':'';
  document.getElementById('restart-required').hidden=!value;
 }
 function create(section){
  const form=document.createElement('form');form.className='card settings-form';form.id='settings-'+section.group+'-form';
  const heading=document.createElement('h3');heading.textContent=section.title;form.append(heading);
  const inputs={};
  for(const field of section.fields){
   const label=document.createElement('label');if(field.type==='checkbox')label.className='checkbox-row';
   const caption=document.createElement('span');caption.textContent=field.label;
   const input=document.createElement(field.type==='select'?'select':'input');input.id='settings-'+section.group+'-'+field.key;input.name=field.key;
   if(field.type==='select')for(const [value,text] of field.options){const option=document.createElement('option');option.value=value;option.textContent=text;input.append(option);}
   else input.type=field.type;
   for(const attr of ['min','max','step'])if(field[attr]!=null)input.setAttribute(attr,field[attr]);
   if(field.type==='password'){input.autocomplete='new-password';input.placeholder='留空保留现有密钥';input.maxLength=2048;}
   else if(field.type==='text'||field.type==='url')input.maxLength=500;
   if(['model','voice'].includes(field.key)||field.type==='number')input.required=true;
   label.append(caption,input);if(field.help){const help=document.createElement('small');help.className='field-help';help.textContent=field.help;label.append(help);}
   form.append(label);inputs[field.key]=input;
  }
  const note=document.createElement('p');note.className='subtle';form.append(note);
  const save=document.createElement('button');save.type='submit';save.textContent='保存（重启后生效）';form.append(save);
  const message=document.createElement('p');message.className='form-status';message.setAttribute('role','status');form.append(message);
  const state={section,form,inputs,note,message,save,saved:{},busy:false};forms.set(section.group,state);
  function providerView(){
   if(!inputs.provider)return;
   const ark=inputs.provider.value==='ark';
   for(const name of ['base_url','model']){inputs[name].closest('label').hidden=ark;inputs[name].disabled=ark;}
   note.textContent=ark?'方舟使用内置语音协议和地址，只需配置 API Key'+(section.group==='tts'?'与音色。':'。'):'使用 MiMo 语音接口。';
  }
  state.providerView=providerView;
  if(inputs.provider)inputs.provider.addEventListener('change',()=>{
   if(inputs.provider.value==='mimo'&&state.saved.provider!=='mimo'){
    inputs.base_url.value='https://api.xiaomimimo.com/v1';inputs.model.value=section.group==='asr'?'mimo-v2.5-asr':'mimo-v2.5-tts';if(inputs.voice)inputs.voice.value='mimo_default';
   }providerView();
  });
  form.addEventListener('submit',async event=>{
   event.preventDefault();if(state.busy||!form.reportValidity())return;
   const changes={};for(const field of section.fields){
    const input=inputs[field.key];if(input.disabled)continue;
    const value=field.type==='checkbox'?input.checked:field.type==='number'?Number(input.value):input.value.trim();
    if(field.key==='api_key'){if(value)changes.api_key=value;}
    else if(value!==state.saved[field.key])changes[field.key]=value;
   }
   if(!Object.keys(changes).length){message.textContent='没有修改，无需保存。';return;}
   state.busy=true;[...form.elements].forEach(input=>input.disabled=true);message.textContent='正在保存…';message.dataset.error='false';
   try{
    const response=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({[section.group]:changes})});
    const data=await response.json();if(!response.ok||!data.ok)throw Error(errors[data.error]||'保存失败，请检查参数后重试。');
    fill(state,data.settings[section.group]);pending(data.restart_required);message.textContent='已保存，重新启动 PC 服务后生效。';
   }catch(error){message.textContent=error.message;message.dataset.error='true';}
   finally{state.busy=false;[...form.elements].forEach(input=>input.disabled=false);providerView();}
  });
  document.getElementById(section.target).append(form);return state;
 }
 function fill(state,values){
  state.saved={...values};for(const field of state.section.fields){const input=state.inputs[field.key];if(field.type==='checkbox')input.checked=values[field.key]===true;else input.value=field.key==='api_key'?'':(values[field.key]??'');}
  if(state.inputs.api_key)state.inputs.api_key.placeholder=values.api_key_set?'密钥已保存；留空保留':'尚未设置密钥';state.providerView();
 }
 async function load(){
  if(loading||loaded)return;loading=true;
  try{
   const response=await fetch('/api/settings',{cache:'no-store'});if(!response.ok)throw Error();const data=await response.json();
   for(const section of sections)fill(create(section),data.settings[section.group]);
   const api=document.getElementById('settings-api-forms'),aux=document.getElementById('assistant-model-panel');api.insertBefore(aux,document.getElementById('settings-asr-form'));
   pending(data.restart_required);loaded=true;
  }catch{document.getElementById('settings-restart-state').textContent='设置暂不可用，可切回后重试。';}
  finally{loading=false;}
 }
 window.addEventListener('robot:page-changed',event=>{if(event.detail.page==='settings')load();});
})();
