(() => {
 'use strict';
 const keys=['codex_wake','computer_music','iot_devices'];
 const names={codex_wake:'Codex 唤醒',computer_music:'电脑音乐控制',iot_devices:'物联网接入'};
 const status=document.getElementById('integrations-status');let current=null,busy=false;
 function render(data){
  current=data.features;
  for(const key of keys){
   const input=document.getElementById('feature-'+key);
   input.checked=current[key]===true;input.disabled=busy;
   const state=document.getElementById('feature-state-'+key);
   state.textContent=current[key]?'已开启':'已关闭';state.dataset.enabled=String(current[key]);
  }
  window.dispatchEvent(new CustomEvent('robot:integrations-changed',{detail:data}));
  if(data.load_error)status.textContent='功能配置读取异常，当前已暂停接入；重新保存开关可恢复。';
 }
 async function request(body){
  const response=await fetch('/api/integrations',body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{cache:'no-store'});
  const data=await response.json();if(!response.ok||!data.ok)throw Error(data.error||'request_failed');return data;
 }
 async function poll(){if(busy)return;try{const first=current===null;const data=await request();render(data);if(first&&!data.load_error)status.textContent='开关已同步，修改后立即生效。';}catch{status.textContent='暂时无法读取功能状态。';}}
 for(const key of keys){document.getElementById('feature-'+key).addEventListener('change',async event=>{
  if(busy||!current)return;
  const enabled=event.target.checked;busy=true;
  for(const name of keys)document.getElementById('feature-'+name).disabled=true;
  status.textContent='正在保存…';
  try{const data=await request({features:{[key]:enabled}});render(data);status.textContent=names[key]+(enabled?'已开启':'已关闭')+'，立即生效。';}
  catch{event.target.checked=current[key];status.textContent='保存失败，开关未更改，请重试。';}
  finally{busy=false;for(const name of keys)document.getElementById('feature-'+name).disabled=false;}
 });}
 poll();setInterval(poll,4000);
})();
