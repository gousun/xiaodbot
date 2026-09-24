await eda.dmt_Schematic.modifySchematicName('713a1f8c212abd03', 'spheribot-driver');
const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
const dp = (pages || []).find(p => (p.parentSchematicUuid || p.schematicUuid) === '713a1f8c212abd03');
if (!dp) return { err: 'no driver page', pages: (pages || []).map(p => ({ id: p.uuid, parent: p.parentSchematicUuid || p.schematicUuid })) };
const tab = await eda.dmt_EditorControl.openDocument(dp.uuid);
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
return { named: true, driverPage: dp.uuid, tab, docType: doc && doc.documentType };
