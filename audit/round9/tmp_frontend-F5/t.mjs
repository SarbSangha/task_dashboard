import { presetRange } from './format.mjs';
const RealDate = Date;
for (const iso of ['2026-11-29T02:00:00+05:30','2026-11-29T12:00:00+05:30']) {
  const fixed = new RealDate(iso).getTime();
  globalThis.Date = class extends RealDate { constructor(...a){ super(...(a.length?a:[fixed])); } };
  console.log(iso, ['today','7d','month','prev_month','quarter'].map(p=>p+'='+JSON.stringify(presetRange(p))).join(' '));
}
