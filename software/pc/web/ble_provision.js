(() => {
  const $=id=>document.getElementById(id);
  const connect=$('ble-connect'),submit=$('ble-submit'),result=$('ble-result');
  if(!connect||!submit||!result)return;
  let state=null,busy=false,lastJob=null,polling=false,formError="";
  const labels={maintenance:'固件更新中，暂停蓝牙配网。',starting:'PC 蓝牙服务正在启动…',network_online:'机器人已通过局域网连接，蓝牙保持关闭。',scanning:'正在自动扫描机器人蓝牙…',waiting:'等待机器人进入蓝牙配网；离线约三十秒或长按设备按键五秒。',checking_pairing:'已发现机器人，正在检查 Windows 配对状态…',pairing_required:'已发现机器人：请先在 Windows 蓝牙设置输入机器人屏幕六位码配对，完成后将自动连接。',connecting:'正在自动连接机器人蓝牙…',connected:'已自动连接，可以提交 Wi-Fi 配置。',switching:'配置已发送，机器人正在关闭蓝牙并切换 Wi-Fi…',multiple_devices:'发现多个配网中的机器人，请先关闭其他机器人的配网，再重新扫描。',connect_failed:'自动连接未完成，稍后重试；请确认 Windows 配对有效。',dependency_missing:'PC 蓝牙组件尚未安装，请检查服务环境。',unsupported:'本机服务暂不支持原生蓝牙。',unavailable:'PC 蓝牙不可用，请确认系统蓝牙已开启。'};
  const jobs={sending:'正在通过加密蓝牙发送配置…',connecting:'配置已接收，蓝牙断开属于正常切换，等待本次网络确认…',connected:'配网成功：Wi-Fi 和 PC 均已连接，配置已保存。',failed_restored:'连接失败，机器人正在恢复原配置。',save_failed:'保存失败，请核对网络状态后重试。',invalid_config:'配置无效，原配置未修改。',uncertain:'未收到本次配网确认，请检查网络或重新连接蓝牙查看结果。'};
  function paint(){
    const job=state?.job;
    const pending=job&&['sending','connecting'].includes(job.state);
    connect.disabled=busy||!!pending;
    submit.disabled=busy||!!pending||state?.phase!=='connected'||!state?.connection_id;
    if(busy)return;
    result.textContent=formError||(job&&job.id===lastJob?jobs[job.state]:null)||labels[state?.phase]||'等待 PC 蓝牙服务…';
    if(state?.device_name)result.textContent+=' 设备：'+state.device_name;
  }
  async function api(path,payload){
    const response=await fetch('/api/device/ble/'+path,{method:payload?'POST':'GET',headers:payload?{'Content-Type':'application/json'}:{},body:payload?JSON.stringify(payload):undefined,cache:'no-store',signal:AbortSignal.timeout(5000)});
    const data=await response.json();
    if(!response.ok||!data.ok)throw Error(data.error||'unavailable');
    return data;
  }
  async function poll(){
    if(polling)return;polling=true;
    try{state=await api('status');paint();}
    catch(_){if(!busy)result.textContent='PC 蓝牙服务暂不可用，稍后自动重试。';}
    finally{polling=false;}
  }
  connect.addEventListener('click',async()=>{
    formError='';busy=true;paint();
    try{state=await api('scan',{});}
    catch(_){formError='无法重新扫描，请检查 PC 服务。';}
    finally{busy=false;paint();}
  });
  submit.addEventListener('click',async()=>{
    if(!state?.connection_id||busy)return;
    formError='';busy=true;paint();
    const payload={ssid:$('wifi-ssid').value,password:$('wifi-password').value,connection_id:state.connection_id};
    const address=$('ble-ws-url').value.trim();if(address)payload.ws_url=address;
    try{const data=await api('provision',payload);lastJob=data.job_id;}
    catch(error){
      const errors={maintenance:'固件更新中，请完成后再配网。',invalid_config:'Wi-Fi 名称需为 1–32 字节、密码不超过 63 字节。',invalid_address:'请填写有效的局域网 PC 地址，或留空保留原地址。',config_too_long:'配置过长，请缩短名称或地址。',busy:'配网正在进行，请等待结果。',connection_changed:'蓝牙连接已变化，请等待自动连接后重试。'};
      formError=errors[error.message]||'提交未完成，请检查 PC 蓝牙服务。';
      result.textContent=formError;
      return;
    }finally{payload.password='';$('wifi-password').value='';busy=false;connect.disabled=false;}
    await poll();
  });
  for(const id of ['wifi-ssid','wifi-password','ble-ws-url'])$(id).addEventListener('input',()=>{formError='';});
  poll();setInterval(poll,1000);
})();
