const keys = [
  '0603WAF22R0', '0603WAF22', '1206W4FR150', '1206 R150', '0.15R',
  'CL10B103', 'CL10A105', 'CL10A225', 'CL10A475', 'CL10A106', 'CL21A226', 'CL21A106',
  '100uF 16V', 'VT 100uF', 'Header2PX1', 'Header3PX1', 'Header8PX1', 'Header1X8',
  'XH2.0MM-2P', 'XH-2P', 'PH2.0-2P',
  'USBLC6-2SC6', 'PAM8302AASCR', 'PAM8302A', 'MAX17048G', 'MAX17048 TDFN',
  'SWPA3015', 'CD32 2.2UH', '2.2UH 3A', '功率电感 2.2UH'
];
const out = {};
for (const key of keys) {
  try {
    const res = await eda.lib_Device.search(key);
    out[key] = (res || []).slice(0, 4).map(r => ({
      name: r.name,
      uuid: r.uuid,
      libraryUuid: r.libraryUuid,
      sym: r.symbolName || (r.symbol && r.symbol.name),
      fp: r.footprintName || (r.footprint && r.footprint.name)
    }));
  } catch (e) {
    out[key] = { error: String(e).slice(0, 100) };
  }
}
return out;
