const keys = [
  'C25803', 'WAF22R0', '0603WAF220JT5E', '0603WAF20R0T5E', '0603WAF24R0T5E',
  'R150', '1206W4FR150JT5E', 'CSRN1206', 'LR1206-R150', '0.2R 1206', '1206W4FR200',
  'Header1X3', 'Header1X2', 'PH2.0-3P', 'PH2.0-8P', '1X8 2.54', 'XH2.0MM-2P',
  'SWPA3015S2R2', 'SWPA3015S6R8', 'CKST0502', 'SPM4015', 'SWPA3015S100MT'
];
const out = {};
for (const key of keys) {
  try {
    const res = await eda.lib_Device.search(key);
    out[key] = (res || []).slice(0, 4).map(r => ({
      name: r.name,
      uuid: r.uuid,
      libraryUuid: r.libraryUuid,
      fp: r.footprintName || (r.footprint && r.footprint.name)
    }));
  } catch (e) {
    out[key] = { error: String(e).slice(0, 100) };
  }
}
return out;
