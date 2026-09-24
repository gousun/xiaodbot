const out = {};
try {
  const wids = await eda.sch_PrimitiveWire.getAllPrimitiveId();
  out.wires = (wids || []).length;
  if (wids && wids.length) out.wDel = await eda.sch_PrimitiveWire.delete(wids);
} catch (e) { out.we = String(e).slice(0, 100); }
try {
  const attrs = await eda.sch_PrimitiveAttribute.getAllPrimitiveId ? await eda.sch_PrimitiveAttribute.getAllPrimitiveId() : null;
  out.attrs = (attrs || []).length;
  if (attrs && attrs.length) out.aDel = await eda.sch_PrimitiveAttribute.delete(attrs);
} catch (e) { out.ae = String(e).slice(0, 120); }
return out;
