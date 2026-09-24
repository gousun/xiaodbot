const out = {};
const w = await eda.sch_PrimitiveWire.getAll('I2C_SDA');
out.sdaCount = (w || []).length;
out.sdaLines = (w || []).map(x => { try { return x.getState_Line(); } catch (e) { return String(e); } });
out.ampCount = ((await eda.sch_PrimitiveWire.getAll('AMP_SD')) || []).length;
out.ledkCount = ((await eda.sch_PrimitiveWire.getAll('LED_K')) || []).length;
const t = await eda.sch_PrimitiveWire.create([3000, 3000, 3000, 3100], 'TEST_NET_XYZ');
out.fresh = t ? t.getState_Net() : 'null';
if (t) { try { await eda.sch_PrimitiveWire.delete(t.getState_PrimitiveId()); out.freshDeleted = true; } catch (e) { out.freshDeleted = String(e); } }
const t2 = await eda.sch_PrimitiveWire.create([90, 1865, 90, 1900], 'LED_K');
out.ledkTry = t2 ? { net: t2.getState_Net(), id: t2.getState_PrimitiveId() } : 'null';
const t3 = await eda.sch_PrimitiveWire.create([140, 1580, 140, 1620], 'AMP_SD');
out.ampTry = t3 ? { net: t3.getState_Net() } : 'null';
return out;
