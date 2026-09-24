try {
  await eda.sch_PrimitiveComponent.modify('d788eda17d5174a7', { designator: 'U1', name: 'ESP32-S3-WROOM-1-N16R8' });
  return { ok: true };
} catch (e) {
  return { ok: false, e: String(e).slice(0, 150) };
}
