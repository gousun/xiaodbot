const libs = await eda.lib_LibrariesList.getAllLibrariesList();
return (libs || []).map(l => ({
  uuid: l.uuid || l.libraryUuid,
  name: l.name || l.libraryName,
  type: l.type || l.libraryType
}));
