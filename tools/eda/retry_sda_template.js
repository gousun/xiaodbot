const ITEMS = [
  { ref: 'U11', pin: '27', net: 'I2C_SDA' },
  { ref: 'U12', pin: '27', net: 'I2C_SDA' },
  { ref: 'J20', pin: '9', net: 'I2C_SDA' }
];
const pinsData = PINS_JSON;
const out = []; let ok = 0, err = 0;
for (const it of ITEMS) {
  const info = pinsData[it.ref];
  const p = (info && info.pins || []).find(q => q.n === it.pin);
  if (!p) { out.push({ ...it, e: 'no pin' }); err++; continue; }
  const cx = info.cx || 0, cy = info.cy || 0;
  const dy = (p.y >= cy) ? 35 : -35;
  try {
    const w = await eda.sch_PrimitiveWire.create([p.x, p.y, p.x, p.y + dy], it.net, '#FF8800', 3);
    if (w) { ok++; } else { err++; out.push({ ...it, e: 'wire null' }); }
  } catch (e) { err++; out.push({ ...it, e: String(e).slice(0, 80) }); }
}
return { ok, err, out };
