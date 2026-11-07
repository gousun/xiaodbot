(() => {
'use strict';
const $=id=>document.getElementById(id), select=$('iot-pending');let pending=[],busy=false;
const states={queued:'等待提醒',submitted:'正在提醒',played:'已完整提醒',failed:'提醒失败',uncertain:'结果未确认',expired:'消息已过期',cancelled:'已取消',disabled:'功能关闭，未处理'};
async function request(path,body){const r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{cache:'no-store'});const d=await r.json();if(!r.ok||!d.ok)throw Error(d.error||'请求失败');return d;}
function fields(){const item=pending.find(x=>x.id===select.value);$('iot-fields').textContent=item?'设备字段：'+Object.entries(item.fields).map(([k,t])=>k+'（'+t+'）').join('、'):'';}
select.addEventListener('change',fields);
async function poll(){
 if(busy)return;
 try{
  const d=await request('/api/iot/status');pending=d.pending;
  if(d.enabled===false)$('iot-status').textContent='物联网接入已关闭，不处理新消息或触发唤醒。蓝牙配网仍可使用。';
  else if(d.radio?.state==='iot_low_memory')$('iot-status').textContent='蓝牙尚未开启：内部内存不足，当前优先保持网络和语音。';
  else if(d.radio?.state==='iot_radio_error')$('iot-status').textContent='蓝牙启动失败，网络和语音保持运行。';
  else if(d.radio?.state==='iot_recovery_only')$('iot-status').textContent='蓝牙启动保护已启用，网络保持运行；请检查启动日志。';
  else if(d.radio?.active)$('iot-status').textContent='蓝牙常开，Wi-Fi并行；'+(d.radio.connected?'有设备正在连接。':'等待设备消息。');
  else $('iot-status').textContent='蓝牙尚未就绪，等待机器人连接或启动完成。';
  const current=select.value;select.replaceChildren();
  if(!pending.length){const opt=new Option('等待新设备连接','');select.append(opt);}
  for(const item of pending)select.append(new Option(item.model+' · '+item.id,item.id));
  if(pending.some(x=>x.id===current))select.value=current;fields();
  for(const input of $('iot-register-form').querySelectorAll('input,select'))input.disabled=d.enabled===false;
  $('iot-register').disabled=d.enabled===false||!pending.length;
  const devices=$('iot-devices');devices.replaceChildren();
  if(!d.devices.length)devices.textContent='尚未登记设备。';
  for(const dev of d.devices){const row=document.createElement('p'),label=document.createElement('span'),remove=document.createElement('button');label.textContent=[dev.location,dev.name,dev.id].filter(Boolean).join(' · ');remove.type='button';remove.textContent='移除';remove.onclick=async()=>{if(confirm('移除此设备并停止接收其提醒？')){await request('/api/iot/remove',{id:dev.id});poll();}};row.append(label,' ',remove);devices.append(row);}
  const events=$('iot-events');events.replaceChildren();
  for(const event of d.events){const row=document.createElement('p');const dev=d.devices.find(x=>x.id===event.device);row.textContent=`${new Date(event.created*1000).toLocaleTimeString()} · ${dev?.name||event.device} · ${event.key}：${event.value} · ${states[event.state]||event.state}`;events.append(row);}
  if(!d.events.length)events.textContent='尚无消息。';
 }catch{$('iot-status').textContent='暂时无法读取设备列表。';}
}
$('iot-register-form').addEventListener('submit',async e=>{e.preventDefault();busy=true;$('iot-register').disabled=true;
 try{await request('/api/iot/register',{id:select.value,name:$('iot-name').value.trim(),location:$('iot-location').value.trim(),category:$('iot-category').value,key:$('iot-key').value.trim()});$('iot-key').value='';$('iot-status').textContent='已登记，下次连接即可触发提醒。';}
 catch(error){$('iot-status').textContent=({feature_disabled:'请先开启物联网接入。',pairing_key_mismatch:'密钥与该设备不匹配。',discovery_expired:'登记请求已过期，请让设备重新连接。'}[error.message]||'登记失败，请检查设备资料。');}
 finally{busy=false;poll();}
});
$('iot-status').textContent='等待设备连接；消息由云端对话回复，不直接作为设备动作指令。';poll();setInterval(poll,2000);
window.addEventListener('robot:integrations-changed',()=>poll());
})();
