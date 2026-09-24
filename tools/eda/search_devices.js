async function(eda) {
  const keys = [
    'ESP32-S3-WROOM-1', 'BQ24075', 'TPS562201', 'ES8311', 'PAM8302A',
    'MAX17048', 'USBLC6-2SC6', 'PCA9685', 'DRV8833', 'MT3608',
    'AP2112', 'MMBT3904', 'MMBT3906', 'SS34', 'P6KE6V8', 'PESD5V0',
    'TYPE-C', 'R0603', 'C0603', 'LED0603', '2.2uH', '6.8uH',
    'SW-TH', 'HDR-2.54', 'CMC-9745', 'XH-2P', 'SPH0414'
  ];
  const out = {};
  for (const key of keys) {
    try {
      const res = await eda.lib_Device.search(key, undefined, undefined, 5, 1);
      out[key] = (res || []).slice(0, 5).map(r => ({
        name: r.name || r.deviceName || r.friendlyName,
        uuid: r.uuid,
        libraryUuid: r.libraryUuid,
        desc: r.description || r.desc,
        supplier: r.supplier || r.supplierName,
        supplierPart: r.supplierId || r.supplierPartNumber || r.supplierPart
      }));
    } catch (e) {
      out[key] = { error: String(e) };
    }
  }
  return out;
}
