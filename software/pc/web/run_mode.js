(() => {
 'use strict';
 const badge=document.getElementById('run-mode-badge');
 const state=document.getElementById('run-mode-state');
 const note=document.getElementById('run-mode-note');
 const buttons={pc:document.getElementById('run-mode-pc'),standalone:document.getElementById('run-mode-standalone')};
 const labels={pc:'依赖 PC',standalone:'独立运行'};
 let current=null,busy=false;
 // 设备是模式的唯一权威。这里只做展示与转发，断连时宁可显示“未知”，
 // 也不缓存一个可能和设备不一致的模式（否则按钮会撒谎）。
 function render(data){
  current=data.run_mode;
  const known=current==='pc'||current==='standalone';
  badge.dataset.runMode=known?current:'unknown';
  badge.textContent='模式 · '+(known?labels[current]:'未知');
  state.textContent=known?labels[current]:'未知';
  const usable=Boolean(data.connected)&&!busy;
  for(const [mode,button] of Object.entries(buttons)){
   button.disabled=!usable;
   button.setAttribute('aria-pressed',String(known&&current===mode));
  }
  window.dispatchEvent(new CustomEvent('robot:run-mode-changed',{detail:data}));
 }
 function describe(data){
  if(!data.connected)return '设备未连接：模式以设备当前状态为准，连上后才能切换。';
  // 指纹由设备上报，控制台不回显密钥，只能靠它判断“要不要重新下发”。
  const drift=Boolean(data.console_fingerprint&&data.device_fingerprint&&
   data.console_fingerprint!==data.device_fingerprint);
  if(data.run_mode==='standalone')return data.cloud_ready===false
   ?'设备已切到独立运行，但还没配云端凭据（ASR/对话/TTS），现在叫醒它不会有回复。'
   :(drift?'设备正在独立运行，但设备上的凭据与“设置”页不同，下次切换会自动下发。'
    :'设备正在自己连云端语音与对话，电脑可继续接入观察。');
  if(drift)return '切到独立模式时会把“设置”页里的云端凭据一并下发到设备。';
  return '语音、对话与动作规划在电脑上执行，设备只负责动作。';
 }
 async function request(body){
  const response=await fetch('/api/device/run-mode',body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{cache:'no-store'});
  const data=await response.json();if(!response.ok||!data.ok)throw Error(data.error||'request_failed');return data;
 }
 async function poll(){
  if(busy)return;
  try{const data=await request();render(data);note.textContent=describe(data);}
  catch{note.textContent='暂时无法读取设备模式。';}
 }
 for(const [mode,button] of Object.entries(buttons)){
  button.addEventListener('click',async()=>{
   if(busy||current===mode)return;
   busy=true;for(const item of Object.values(buttons))item.disabled=true;
   note.textContent='正在切换…';
   try{const data=await request({mode});render(data);
    note.textContent=data.cloud_unsupported
     ?'设备已切换，但固件不支持凭据下发，需要先升级固件才能在独立模式下对话。'
     :data.cloud_synced
      ?'已下发切换请求，并同时把云端凭据更新到设备，等待设备确认…'
      :'已下发切换请求，等待设备确认…';}
   catch(error){note.textContent=error.message==='firmware_too_old'
    ?'设备固件还不支持独立模式，请先升级固件。'
    :error.message==='cloud_not_configured'
     ?'先在“设置 → 独立模式云端接口”里补齐 ASR、对话、TTS 三项。'
     :error.message==='device is not connected'?'设备未连接，模式未更改。':'切换失败，模式未更改，请重试。';}
   finally{busy=false;setTimeout(poll,1200);}
  });
 }
 poll();setInterval(poll,4000);
})();
