(() => {
 'use strict';
 const $=id=>document.getElementById(id),form=$('assistant-model-form');
 const status=$('assistant-model-status'),provider=$('assistant-provider'),url=$('assistant-base-url'),model=$('assistant-model-name'),key=$('assistant-api-key');
 let profile=null,usePrimary=false,busy=false;
 const errors={cloud_https_required:'云端地址必须使用 HTTPS',local_address_required:'本地类型请使用本机或局域网 IP 地址',cloud_api_key_required:'请填写 API Key，或使用主对话云端配置',assistant_connection_failed:'连接失败，请检查地址、模型名和凭据',assistant_response_invalid:'模型响应不符合接口要求',voice_stop_unconfirmed:'当前语音会话尚未停止，请稍后重试',invalid_model_url:'服务地址格式不正确',assistant_update_busy:'另一项配置更新正在进行'};
 function render(data) {
  profile=data;provider.value=data.provider;url.value=data.base_url;model.value=data.model;key.value='';usePrimary=false;
  $('assistant-key-state').textContent=data.api_key_set?'已保存密钥；留空保留，密钥不回显。':'尚未保存密钥；无鉴权的本地接口可留空。';
  $('assistant-primary-cloud').disabled=!data.primary_cloud_available;
  $('hybrid-mode-state').textContent='混合 · 云端主对话与语音 / 辅助模型：'+(data.provider==='cloud'?'云端 API':'本地接口');
 }
 async function read() {
  const response=await fetch('/api/assistant-model',{cache:'no-store'});if(!response.ok)throw Error('辅助模型配置暂不可用');
  const data=await response.json();render(data);
 }
 function payload(){return usePrimary?{use_primary_cloud:true}:{provider:provider.value,base_url:url.value.trim(),model:model.value.trim(),api_key:key.value.trim()};}
 async function submit(test) {
  if(busy||!form.reportValidity())return;busy=true;
  const controls=[...form.querySelectorAll('button,input,select')];controls.forEach(x=>x.disabled=true);
  status.textContent=test?'正在测试模型连接…':'正在测试连接并应用配置…';
  try {
   const response=await fetch('/api/assistant-model'+(test?'/test':''),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload())});
   const data=await response.json();if(!response.ok||!data.ok)throw Error(errors[data.error]||'配置未应用，请检查接口参数后重试');
   if(!test){render(data);status.textContent='已保存并应用，新任务将使用这个辅助模型。';}
   else status.textContent='连接正常 · '+data.elapsed_ms+' ms';
  } catch(error){status.textContent=error.message;}
  finally {controls.forEach(x=>x.disabled=false);busy=false;if(profile)$('assistant-primary-cloud').disabled=!profile.primary_cloud_available;}
 }
 $('assistant-close').addEventListener('click',()=>read().then(()=>status.textContent='已读取保存的配置。').catch(error=>status.textContent=error.message));
 form.addEventListener('submit',event=>{event.preventDefault();submit(false);});
 $('assistant-test').addEventListener('click',()=>submit(true));
 for(const input of [provider,url,model,key])input.addEventListener('input',()=>{usePrimary=false;});
 $('assistant-primary-cloud').addEventListener('click',()=>{
  if(!profile||!profile.primary_cloud_available)return;
  provider.value='cloud';url.value=profile.primary_cloud.base_url;model.value=profile.primary_cloud.model;key.value='';usePrimary=true;
  $('assistant-key-state').textContent='将复用主对话云端凭据，密钥不会返回浏览器。';status.textContent='已选择主对话云端配置，可先测试连接。';
 });
 $('shutdown-service-btn').addEventListener('click',async()=>{
  if(!confirm('关闭 PC 服务将停止对话、提醒和机器人连接。确认关闭吗？'))return;
  const button=$('shutdown-service-btn'),state=$('service-shutdown-state');button.disabled=true;state.textContent='正在请求关闭…';
  try{
   const response=await fetch('/api/service/shutdown',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirm:true})});
   const data=await response.json();if(!response.ok||!data.ok)throw Error();
   state.textContent='服务正在关闭；重新运行启动程序可恢复。';
   for(const id of ['send-btn','assistant-save'])if($(id))$(id).disabled=true;
  } catch{button.disabled=false;state.textContent='未确认关闭，请检查服务状态。';}
 });
 read().catch(()=>{});
})();
