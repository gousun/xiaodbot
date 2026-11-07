(() => {
  'use strict';
  const list=document.getElementById('memory-candidates');
  const categories={profile:'个人资料',preference:'偏好',relationship:'人际关系',experience:'经历',plan:'计划',other:'其他'};
  let busy=false;
  async function refresh() {
    if(busy)return;busy=true;
    try {
      const response=await fetch('/api/memory/candidates',{cache:'no-store'});
      if(!response.ok)throw Error();
      const data=await response.json();list.replaceChildren();
      const summary=document.getElementById('memory-summary');
      if(summary)summary.textContent=data.automatic_save?'对话记忆 · 本地自动判断':'对话记忆 · 候选';
      const items=(data.items||[]).flatMap(row=>(row.facts||[]).map(fact=>({...fact,backend:row.backend})));
      for(const item of items.slice(0,12)) {
        const paragraph=document.createElement('p');
        paragraph.textContent=item.text+' · '+(categories[item.kind]||'其他')+' · '+(item.saved?'已保存':item.long_term?'长期候选':'未保存');
        list.append(paragraph);
      }
      if(!items.length)list.textContent=data.error==='confirmed_identity_required'?'请先确认当前说话者的记忆归属':data.error?'记忆整理暂不可用':'暂无需要长期保存的新信息';
    } catch {list.textContent='候选状态暂不可用';}
    finally {busy=false;}
  }
  refresh();setInterval(refresh,5000);
})();
