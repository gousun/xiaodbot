const w = await eda.sch_PrimitiveWire.getAll();
const nets = {};
for (const x of w || []) {
  const n = x.getState_Net();
  nets[n] = (nets[n] || 0) + 1;
}
return nets;
