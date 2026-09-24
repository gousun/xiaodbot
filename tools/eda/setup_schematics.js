const info = await eda.dmt_Project.getCurrentProjectInfo();
const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
const boards = await eda.dmt_Board.getAllBoardsInfo();
return {
  project: { uuid: info && info.uuid, name: info && info.name, friendly: info && info.friendlyName },
  schematics: (schs || []).map(s => ({ uuid: s.uuid, name: s.name })),
  boards: (boards || []).map(b => ({ name: b.name }))
};
