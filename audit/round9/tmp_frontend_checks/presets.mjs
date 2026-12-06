// Run with TZ=Asia/Kolkata. Fakes "now" and checks the report presets.
const mod = await import(new URL('./format.mjs', import.meta.url));
const RealDate = Date;
function at(iso) {
  globalThis.Date = class extends RealDate { constructor(...a) { super(...(a.length ? a : [iso])); } static now() { return new RealDate(iso).getTime(); } };
}
const cases = [
  ['2026-11-29T02:00:00+05:30', 'today', '2026-11-29', '2026-11-29'],
  ['2026-11-29T02:00:00+05:30', 'month', '2026-11-01', '2026-11-29'],
  ['2026-11-29T15:00:00+05:30', 'prev_month', '2026-10-01', '2026-10-31'],
  ['2026-11-29T01:00:00+05:30', 'quarter', '2026-10-01', '2026-11-29'],
  ['2026-11-29T15:00:00+05:30', '7d', '2026-11-23', '2026-11-29'],
];
let failed = 0;
for (const [now, preset, s, e] of cases) {
  at(now);
  const r = mod.presetRange(preset);
  const ok = r.start === s && r.end === e;
  if (!ok) failed++;
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${preset} at ${now} -> ${r.start}..${r.end} (want ${s}..${e})`);
}
globalThis.Date = RealDate;
process.exitCode = failed ? 1 : 0;
