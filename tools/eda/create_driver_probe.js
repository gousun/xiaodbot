try {
  const r = await eda.dmt_Schematic.createSchematic();
  return { t: typeof r, v: String(r) };
} catch (e) {
  return { err: String(e).slice(0, 150) };
}
