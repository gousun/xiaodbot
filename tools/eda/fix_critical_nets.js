const out = {};
// 1) delete the two mislabeled test wires if they still exist
for (const id of ['bc166f5d301c57dd']) {
  try { out['del_' + id] = await eda.sch_PrimitiveWire.delete(id); } catch (e) { out['del_' + id] = String(e); }
}
// t3 (AMP_SD at wrong pin) — find wires whose net is AMP_SD and remove all (there should be none legit yet)
try {
  const amp = await eda.sch_PrimitiveWire.getAll('AMP_SD');
  out.ampFound = (amp || []).map(w => w.getState_PrimitiveId());
  if (amp && amp.length) out.ampDel = await eda.sch_PrimitiveWire.delete(amp.map(w => w.getState_PrimitiveId()));
} catch (e) { out.ampE = String(e).slice(0, 80); }

// 2) correct connections from real pin dump
const P = PINS;
function pinOf(ref, n) {
  const info = P[ref];
  return (info && info.pins || []).find(q => q.n === String(n));
}
const jobs = [
  { ref: 'U11', pin: '10', net: 'AMP_SD' },
  { ref: 'J20', pin: '13', net: 'AMP_SD' },
  { ref: 'J20', pin: '14', net: 'LED_K' },
  { ref: 'U11', pin: '27', net: 'I2C_SDA' },
  { ref: 'U12', pin: '27', net: 'I2C_SDA' },
  { ref: 'J20', pin: '9', net: 'I2C_SDA' }
];
const made = [];
for (const j of jobs) {
  const p = pinOf(j.ref, j.pin);
  if (!p) { made.push({ ...j, e: 'no pin' }); continue; }
  const info = P[j.ref];
  const dy = (p.y >= (info.cy || 0)) ? 35 : -35;
  const w = await eda.sch_PrimitiveWire.create([p.x, p.y, p.x, p.y + dy], j.net, '#0088FF', 3);
  made.push({ ref: j.ref, pin: j.pin, net: j.net, id: w ? w.getState_PrimitiveId() : null, gotNet: w ? w.getState_Net() : null });
}
out.made = made;
// 3) ID-level verify
const ids = made.filter(m => m.id).map(m => m.id);
const got = await eda.sch_PrimitiveWire.get(ids);
out.verify = (got || []).map(w => ({ net: w.getState_Net(), line: w.getState_Line() }));
return out;
