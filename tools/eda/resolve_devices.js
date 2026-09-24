const keys = [
  'ESP32-S3-WROOM-1', 'BQ24075', 'TPS562201', 'ES8311', 'PAM8302',
  'MAX17048', 'USBLC6', 'PCA9685', 'DRV8833', 'MT3608', 'AP2112',
  'MMBT3904', 'MMBT3906', 'SS34', 'P6KE6V8', 'PESD5',
  'TYPE-C', 'USB-C', 'XH-2', 'PH-2', '排针 2.54', '2x8',
  '9745', '驻极体', 'MIC', '轻触开关',
  '0603WAF1002T5E', '0603WAF1001T5E', '0603WAF5101T5E', '0603WAF4701T5E',
  '0603WAF22R0T5E', '0603WAF4700T5E', '0603WAF2201T5E', '0603WAF1801T5E',
  '0603WAF3301T5E', '0603WAF1003T5E', '0603WAF3322T5E', '0603WAF7322T5E',
  '0.15R 1206', '0603 104', '0603 105', '0603 225', '0805 226', '0603 475', '0603 222', '0603 102', '电解 100uF 16V', 'LED 0603', '2.2uH', '6.8uH', 'SOT-23-6 电感 22uH'
];
const out = {};
for (const key of keys) {
  try {
    const res = await eda.lib_Device.search(key);
    out[key] = (res || []).slice(0, 3).map(r => ({
      name: r.name,
      uuid: r.uuid,
      libraryUuid: r.libraryUuid,
      sym: r.symbolName || (r.symbol && r.symbol.name),
      fp: r.footprintName || (r.footprint && r.footprint.name),
      desc: (r.description || '').slice(0, 60)
    }));
  } catch (e) {
    out[key] = { error: String(e).slice(0, 100) };
  }
}
return out;
