(() => {
 'use strict';
 const $=id=>document.getElementById(id),input=$('ota-file'),button=$('ota-upload'),checkButton=$('ota-check'),status=$('ota-status'),progress=$('ota-progress');
 let selected=null,device=null,busy=false,polling=false,selection=0,fileError="";
 const phases={idle:'等待升级',receiving:'接收固件',uploading:'写入机器人',rebooting:'等待重启和重新连接',verifying:'核对镜像并确认启动',done:'升级完成，已确认新固件',error:'升级未完成'};
 async function request(path,data){
  const response=await fetch(path,data===undefined?{cache:'no-store'}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  const result=await response.json();if(!response.ok||!result.ok)throw Error('设备信息暂不可用，请确认机器人已联网。');return result;
 }
 function render(data){
  device=data;const info=data.device_info;
  $('ota-device-info').textContent=!data.connected?'机器人未连接':!data.supported?'当前设备不支持OTA':info?`${info.project_name||'机器人'} · ${info.version||''} · ${info.running_partition||''}`:'机器人已连接，支持无线升级';
  button.disabled=busy||!selected||!data.connected||!data.supported;
  if(fileError&&!busy){status.textContent=fileError;}
  else if(busy||['done','error'].includes(data.phase)){
   status.textContent=phases[data.phase]||'升级进行中';
   const pct=data.phase==='receiving'?35*(data.received_bytes||0)/Math.max(1,data.total_bytes||1):data.phase==='uploading'?35+45*(data.sent_bytes||0)/Math.max(1,data.total_bytes||1):data.phase==='rebooting'?90:data.phase==='verifying'?95:data.phase==='done'?100:0;
   progress.value=Math.max(progress.value,pct);
  }
 }
 async function poll(){if(polling)return;polling=true;try{render(await request('/api/device/ota/status'));}catch{if(busy)status.textContent='等待服务或机器人恢复连接…';}finally{polling=false;}}
 async function check(){render(await request('/api/device/ota/check',{}));}
 checkButton.addEventListener('click',()=>check().catch(error=>status.textContent=error.message));
 input.addEventListener('change',async()=>{
  const ticket=++selection;selected=null;fileError="";button.disabled=true;progress.value=0;
  const file=input.files[0];if(!file){$('ota-file-info').textContent='';return;}
  try{
   if(!file.name.toLowerCase().endsWith('.bin')||file.size<288||file.size>3145728)throw Error('请选择有效的应用固件 .bin（不超过3 MiB）。');
   const buffer=await file.arrayBuffer(),view=new DataView(buffer);
   if(view.getUint8(0)!==0xe9||view.getUint16(12,true)!==9||view.getUint32(32,true)!==0xabcd5432)throw Error('该文件不是ESP32-S3应用固件；请勿选择合并镜像或引导程序。');
   const bytes=new Uint8Array(buffer),project=new TextDecoder().decode(bytes.slice(80,112)).split('\0')[0];
   const digest=new Uint8Array(await crypto.subtle.digest('SHA-256',buffer));const sha256=Array.from(digest,x=>x.toString(16).padStart(2,'0')).join('');
   await check();if(ticket!==selection)return;
   if(device.device_info?.project_name&&project!==device.device_info.project_name)throw Error('固件项目名称与当前机器人不一致。');
   selected={file,sha256};$('ota-file-info').textContent=`${file.name} · ${(file.size/1024).toFixed(0)} KiB · SHA256 ${sha256}`;
   status.textContent='镜像基本检查通过，确认后开始升级。';render(device);
  }catch(error){if(ticket===selection){fileError=error.message;status.textContent=error.message;$('ota-file-info').textContent='未选择可升级镜像';}}
 });
 button.addEventListener('click',()=>{
  if(!selected||busy)return;
  if(!confirm('确认升级机器人固件？升级会暂停当前会话、相机和动作，请保持供电及网络连接。'))return;
  const chosen=selected;busy=true;input.disabled=true;checkButton.disabled=true;button.disabled=true;$('shutdown-service-btn').disabled=true;status.textContent='开始上传固件…';
  const xhr=new XMLHttpRequest();xhr.open('POST','/api/device/ota/upload');xhr.timeout=240000;
  xhr.setRequestHeader('Content-Type','application/octet-stream');xhr.setRequestHeader('X-OTA-Confirm','true');xhr.setRequestHeader('X-Firmware-Name',chosen.file.name.replace(/[^\x20-\x7e]/g,'_').slice(0,120));
  xhr.upload.onprogress=event=>{if(event.lengthComputable)progress.value=Math.max(progress.value,35*event.loaded/event.total);};
  function finished(){busy=false;input.disabled=false;checkButton.disabled=false;$('shutdown-service-btn').disabled=false;poll();}
  xhr.onload=()=>{try{const data=JSON.parse(xhr.responseText);if(xhr.status!==200||!data.ok||data.sha256!==chosen.sha256)throw Error();status.textContent='升级完成，新固件已重连并通过镜像核对。';progress.value=100;selected=null;input.value='';}catch{status.textContent='升级未确认完成，请检查设备状态；不要断电。';}finished();};
  xhr.onerror=xhr.ontimeout=()=>{status.textContent='连接中断或超时，升级结果未确认，请检查设备状态。';finished();};
  xhr.send(chosen.file);
 });
 poll();setInterval(poll,1500);
})();
