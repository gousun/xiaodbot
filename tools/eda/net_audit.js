const w = await eda.sch_PrimitiveWire.getAll();
const nets = {};
for (const x of w || []) {
  const n = x.getState_Net();
  nets[n] = (nets[n] || 0) + 1;
}
let comps = [];
try { comps = await eda.sch_PrimitiveComponent.getAll(); } catch (e) { comps = []; }
const labels = [];
try {
  const attrs = await eda.sch_PrimitiveAttribute.getAll();
  for (const a of attrs || []) {
    try { labels.push(a.getState_Net ? a.getState_Net() : a.getState_Key && a.getState_Key()); } catch (e) {}
  }
} catch (e) {}
return {
  wires: (w || []).length,
  comps: (comps || []).length,
  netCount: Object.keys(nets).length,
  GND: nets['GND'] || 0,
  '3V3': nets['3V3'] || 0,
  I2C_SCL: nets['I2C_SCL'] || 0,
  I2C_SDA: nets['I2C_SDA'] || 0,
  VSYS_or_SYS: (nets['VSYS'] || 0) + (nets['SYS'] || 0),
  '5V': nets['5V'] || 0,
  top: Object.entries(nets).sort((a, b) => b[1] - a[1]).slice(0, 12),
  emptyOrNoName: (nets[''] || 0) + (nets['null'] || 0) + (nets[null] || 0)
};
