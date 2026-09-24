const ITEMS=[{"ref": "R15", "pin": "1", "net": "USBDM_B", "x1": 275, "y1": 470, "x2": 250, "y2": 470}, {"ref": "R15", "pin": "2", "net": "MOD_DM", "x1": 315, "y1": 470, "x2": 340, "y2": 470}, {"ref": "J1", "pin": "SH", "net": "GND", "x1": 115, "y1": 1800, "x2": 235, "y2": 1800}];
const out=[]; let ok=0, err=0;
for (const it of ITEMS) {
  try {
    const w = await eda.sch_PrimitiveWire.create([it.x1,it.y1,it.x2,it.y2], it.net, '#008800', 3);
    if (!w) { err++; out.push({ref:it.ref,pin:it.pin,e:'wire null'}); continue; }
    const l = await eda.sch_PrimitiveAttribute.createNetLabel(it.x2, it.y2, it.net);
    if (!l) { err++; out.push({ref:it.ref,pin:it.pin,e:'label null'}); continue; }
    ok++;
  } catch(e) { err++; out.push({ref:it.ref,pin:it.pin,e:String(e).slice(0,100)}); }
}
return {ok:ok, err:err, fails:out.slice(0,20)};