const out = {};
try {
  const ids = await eda.sch_PrimitiveComponent.getAllPrimitiveId();
  out.comps = (ids || []).length;
  if (ids && ids.length) out.del = await eda.sch_PrimitiveComponent.delete(ids);
} catch (e) { out.e = String(e).slice(0, 120); }
try {
  const wids = await eda.sch_PrimitiveWire.getAllPrimitiveId();
  out.wires = (wids || []).length;
  if (wids && wids.length) out.wDel = await eda.sch_PrimitiveWire.delete(wids);
} catch (e) { out.we = String(e).slice(0, 120); }
return out;
