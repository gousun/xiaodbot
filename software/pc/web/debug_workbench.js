(() => {
 const pages=[...document.querySelectorAll('.workspace-page')],buttons=[...document.querySelectorAll('button[data-debug-page]')];
 function select(name){if(!pages.some(p=>p.id===name+'-page'))name='conversation';pages.forEach(p=>p.hidden=p.id!==name+'-page');buttons.forEach(b=>{if(b.dataset.debugPage===name)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current');});document.body.dataset.debugPage=name;window.dispatchEvent(new CustomEvent('robot:page-changed',{detail:{page:name}}));}
 buttons.forEach(b=>b.addEventListener('click',()=>select(b.dataset.debugPage)));select('conversation');
 const phase=document.getElementById('device-voice-phase'),label=document.querySelector('[data-debug-voice-status]');
 new MutationObserver(()=>label.textContent='语音 · '+phase.textContent).observe(phase,{childList:true,subtree:true,characterData:true});
 let busy=false;async function status(){if(busy)return;busy=true;try{const r=await fetch('/api/device/status',{cache:'no-store'});if(!r.ok)throw Error();const d=await r.json();const device=d.device||d;document.querySelector('[data-debug-device-status]').textContent=device.connected?'机器人已连接':'机器人离线';window.dispatchEvent(new CustomEvent('robot:device-status',{detail:d}));}catch(_){document.querySelector('[data-debug-device-status]').textContent='设备状态暂不可用';}finally{busy=false;}}status();setInterval(status,2000);
})();
