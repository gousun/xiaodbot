(() => {
 'use strict';
 // 云端直连模式凭据：控制台只是“编辑 + 暂存”，真正生效由设备状态帧里的指纹确认。
 // 因此这里从不显示密钥原文，只显示“已保存 / 未填”，避免截图或旁人扫一眼就泄露。
 const form=document.getElementById('cloud-endpoint-form');
 if(!form)return;
 const fields={
  asr_url:document.getElementById('cp-asr-url'),asr_key:document.getElementById('cp-asr-key'),
  asr_model:document.getElementById('cp-asr-model'),
  tts_url:document.getElementById('cp-tts-url'),tts_key:document.getElementById('cp-tts-key'),
  tts_voice:document.getElementById('cp-tts-voice'),tts_resource:document.getElementById('cp-tts-resource'),
  llm_url:document.getElementById('cp-llm-url'),llm_key:document.getElementById('cp-llm-key'),
  llm_model:document.getElementById('cp-llm-model'),
 };
 const vision=document.getElementById('cp-vision');
 const keyState=document.getElementById('cp-key-state');
 const status=document.getElementById('cp-status');
 const buttons={save:document.getElementById('cp-save'),apply:document.getElementById('cp-apply'),
  import:document.getElementById('cp-import'),reload:document.getElementById('cp-reload')};
 const labels={asr_url:'ASR 地址',asr_key:'ASR Key',asr_model:'ASR 模型',
  tts_url:'TTS 地址',tts_key:'TTS Key',llm_url:'对话地址',llm_key:'对话 Key',llm_model:'对话模型'};
 let busy=false,lastFingerprint=null;

 function setBusy(value){
  busy=value;
  for(const button of Object.values(buttons))button.disabled=value;
 }

 function message(text,kind){
  status.textContent=text;
  status.dataset.kind=kind||'';
 }

 function render(data){
  const values=data.values||{};
  for(const [name,node] of Object.entries(fields)){
   if(!node)continue;
   if(name.endsWith('_key')){node.value='';continue;}
   node.value=values[name]||'';
  }
  vision.checked=data.vision!==false;
  lastFingerprint=data.fingerprint||null;
  const keys=data.keys||{};
  keyState.textContent='已保存：ASR '+(keys.asr_key==='set'?'有':'无')+
   '，TTS '+(keys.tts_key==='set'?'有':'无')+'，对话 '+(keys.llm_key==='set'?'有':'无')+
   '。留空表示沿用已保存的密钥。';
  message(describe(data),data.ready?'ok':'warn');
 }

 function describe(data){
  if(!data.ready){
   const missing=(data.missing||[]).map(name=>labels[name]||name);
   return '还缺：'+missing.join('、')+'。补齐后才能切到云端直连模式。';
  }
  if(!data.connected)return '接口已填好。设备未连接，切换时会再比对一次并下发。';
  if(data.device_fingerprint&&data.device_fingerprint===data.fingerprint)
   return '设备上的凭据与本页一致，切换时不会重复写入。';
  if(data.device_fingerprint)
   return '设备上的凭据与本页不同：切到云端直连模式时会自动下发。';
  return '设备尚未上报凭据指纹，切换时会按“不一致”处理并下发一次。';
 }

 async function request(method,path,body){
  const response=await fetch(path,body?{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{method,cache:'no-store'});
  const data=await response.json();
  if(!response.ok||!data.ok)throw Error(data.error||'request_failed');
  return data;
 }

 function collect(){
  const values={vision:Boolean(vision.checked)};
  for(const [name,node] of Object.entries(fields)){
   if(!node)continue;
   // 密钥框留空 = 沿用原值，不把自己的占位文本当成新密钥提交。
   if(name.endsWith('_key')&&node.value.trim()==='')continue;
   values[name]=node.value.trim();
  }
  return values;
 }

 function explain(error){
  const code=error.message||'';
  if(code.startsWith('insecure_'))return '接口地址必须是 https:// 开头，设备不接受明文连接。';
  if(code.startsWith('too_long_'))return '有一项超出设备端长度限制，请缩短后重试。';
  if(code==='device is not connected')return '设备未连接，已保存到本机，等设备上线后切换模式时会下发。';
  if(code==='cloud_endpoint_unavailable')return '服务尚未加载云端接口配置模块。';
  return '操作失败：'+code;
 }

 async function load(){
  try{render(await request('GET','/api/device/cloud-endpoint'));}
  catch(error){message(explain(error),'warn');}
 }

 async function submit(apply){
  if(busy)return;
  setBusy(true);
  message(apply?'正在保存并下发…':'正在保存…');
  try{
   const data=await request('POST','/api/device/cloud-endpoint',{values:collect(),apply});
   render(data);
   if(apply)message('已下发到设备，等待状态帧确认指纹。','ok');
  }catch(error){message(explain(error),'warn');}
  finally{setBusy(false);}
 }

 buttons.save.addEventListener('click',event=>{event.preventDefault();submit(false);});
 buttons.apply.addEventListener('click',()=>submit(true));
 buttons.reload.addEventListener('click',load);
 buttons.import.addEventListener('click',async()=>{
  if(busy)return;
  setBusy(true);
  message('正在读取 PC 现有配置…');
  try{
   const data=await request('GET','/api/device/cloud-endpoint/suggest');
   const suggested=data.suggested||{};
   for(const [name,node] of Object.entries(fields)){
    if(!node)continue;
    const value=suggested[name];
    if(value)node.value=value;
   }
   const notes=data.notes||[];
   message(notes.length?notes.join(' '):'已填入，确认后点保存。',notes.length?'warn':'ok');
  }catch(error){message(explain(error),'warn');}
  finally{setBusy(false);}
 });

 form.addEventListener('submit',event=>{event.preventDefault();submit(false);});
 load();
})();
