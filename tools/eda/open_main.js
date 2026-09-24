const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
const main = (pages || []).find(p => p.uuid === 'fb63da11eb1b54b7') || (pages || [])[0];
const tab = await eda.dmt_EditorControl.openDocument(main.uuid);
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
return { opened: main.uuid, tab, docType: doc && doc.documentType };
