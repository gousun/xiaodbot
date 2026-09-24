const out = {};
try {
  await eda.sch_PrimitiveComponent.modify('d788eda17d5174a7', { name: 'ESP32-S3-WROOM-1-N16R8' });
  out.u1renamed = true;
} catch (e) { out.u1renamed = String(e).slice(0, 120); }
let s2u = null;
try {
  s2u = await eda.dmt_Schematic.createSchematic();
  out.s2create = s2u || 'undefined';
} catch (e) { out.s2create = String(e).slice(0, 120); }
if (s2u) {
  try { await eda.dmt_Schematic.modifySchematicName(s2u, 'spheribot-driver'); out.s2named = true; } catch (e) { out.s2named = String(e).slice(0, 80); }
  const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
  const dp = (pages || []).find(p => (p.parentSchematicUuid || p.schematicUuid) === s2u);
  out.driverPage = dp && dp.uuid;
  if (dp) {
    out.tab = await eda.dmt_EditorControl.openDocument(dp.uuid);
    const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
    out.docType = doc && doc.documentType;
  }
} else {
  const boards = await eda.dmt_Board.getAllBoardsInfo();
  out.boards = (boards || []).map(b => b.name);
}
return out;
