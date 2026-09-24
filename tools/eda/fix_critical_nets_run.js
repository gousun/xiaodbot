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
const P = {"U11": {"ref": "U11", "id": "770cfd348f5a63dd", "k": "PCA9685", "pins": [{"n": "1", "x": 75, "y": 1525}, {"n": "2", "x": 75, "y": 1515}, {"n": "3", "x": 75, "y": 1505}, {"n": "4", "x": 75, "y": 1495}, {"n": "5", "x": 75, "y": 1485}, {"n": "6", "x": 75, "y": 1475}, {"n": "7", "x": 75, "y": 1465}, {"n": "8", "x": 130, "y": 1410}, {"n": "9", "x": 140, "y": 1410}, {"n": "10", "x": 150, "y": 1410}, {"n": "11", "x": 160, "y": 1410}, {"n": "12", "x": 170, "y": 1410}, {"n": "13", "x": 180, "y": 1410}, {"n": "14", "x": 190, "y": 1410}, {"n": "15", "x": 245, "y": 1465}, {"n": "16", "x": 245, "y": 1475}, {"n": "17", "x": 245, "y": 1485}, {"n": "18", "x": 245, "y": 1495}, {"n": "19", "x": 245, "y": 1505}, {"n": "20", "x": 245, "y": 1515}, {"n": "21", "x": 245, "y": 1525}, {"n": "22", "x": 190, "y": 1580}, {"n": "23", "x": 180, "y": 1580}, {"n": "24", "x": 170, "y": 1580}, {"n": "25", "x": 160, "y": 1580}, {"n": "26", "x": 150, "y": 1580}, {"n": "27", "x": 140, "y": 1580}, {"n": "28", "x": 130, "y": 1580}, {"n": "29", "x": 105, "y": 1590}], "cx": 158.10344827586206, "cy": 1498.2758620689656}, "U12": {"ref": "U12", "id": "2ec77f3e72f24296", "k": "PCA9685", "pins": [{"n": "1", "x": 505, "y": 1525}, {"n": "2", "x": 505, "y": 1515}, {"n": "3", "x": 505, "y": 1505}, {"n": "4", "x": 505, "y": 1495}, {"n": "5", "x": 505, "y": 1485}, {"n": "6", "x": 505, "y": 1475}, {"n": "7", "x": 505, "y": 1465}, {"n": "8", "x": 560, "y": 1410}, {"n": "9", "x": 570, "y": 1410}, {"n": "10", "x": 580, "y": 1410}, {"n": "11", "x": 590, "y": 1410}, {"n": "12", "x": 600, "y": 1410}, {"n": "13", "x": 610, "y": 1410}, {"n": "14", "x": 620, "y": 1410}, {"n": "15", "x": 675, "y": 1465}, {"n": "16", "x": 675, "y": 1475}, {"n": "17", "x": 675, "y": 1485}, {"n": "18", "x": 675, "y": 1495}, {"n": "19", "x": 675, "y": 1505}, {"n": "20", "x": 675, "y": 1515}, {"n": "21", "x": 675, "y": 1525}, {"n": "22", "x": 620, "y": 1580}, {"n": "23", "x": 610, "y": 1580}, {"n": "24", "x": 600, "y": 1580}, {"n": "25", "x": 590, "y": 1580}, {"n": "26", "x": 580, "y": 1580}, {"n": "27", "x": 570, "y": 1580}, {"n": "28", "x": 560, "y": 1580}, {"n": "29", "x": 535, "y": 1590}], "cx": 588.1034482758621, "cy": 1498.2758620689656}, "J20": {"ref": "J20", "id": "8dab11ca04c8c345", "k": "HDR2x8", "pins": [{"n": "1", "x": 90, "y": 1905}, {"n": "16", "x": 150, "y": 1835}, {"n": "3", "x": 90, "y": 1895}, {"n": "14", "x": 150, "y": 1845}, {"n": "5", "x": 90, "y": 1885}, {"n": "12", "x": 150, "y": 1855}, {"n": "7", "x": 90, "y": 1875}, {"n": "10", "x": 150, "y": 1865}, {"n": "9", "x": 90, "y": 1865}, {"n": "8", "x": 150, "y": 1875}, {"n": "11", "x": 90, "y": 1855}, {"n": "6", "x": 150, "y": 1885}, {"n": "13", "x": 90, "y": 1845}, {"n": "4", "x": 150, "y": 1895}, {"n": "15", "x": 90, "y": 1835}, {"n": "2", "x": 150, "y": 1905}], "cx": 120.0, "cy": 1870.0}};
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
