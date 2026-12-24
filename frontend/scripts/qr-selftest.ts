/**
 * Self-test for src/lib/qr.ts.
 *
 *   npm run test:qr                     checks that the encoder runs and prints a summary
 *   npm run test:qr -- --dump > x.json  writes matrices for comparison with a reference encoder
 *
 * The dump covers every version 1-10, both EC levels and all 8 masks, so
 * every table entry, alignment position, format/version bit and mask formula
 * is exercised.
 */
import { encodeQr, MAX_VERSION, type EccLevel } from "../src/lib/qr.ts";

const cases: { text: string; ecc: EccLevel; version: number; mask: number; rows: string[] }[] = [];
for (const ecc of ["L", "M"] as EccLevel[]) {
  for (let version = 1; version <= MAX_VERSION; version++) {
    for (let mask = 0; mask < 8; mask++) {
      const text = `v${version}${ecc}${mask}` + "Zx9_-".repeat(version * 2 - 1);
      const qr = encodeQr(text, { ecc, version: Math.max(version, encodeQr(text, { ecc }).version), mask });
      cases.push({ text, ecc, version: qr.version, mask, rows: qr.modules.map((r) => r.map((d) => (d ? "1" : "0")).join("")) });
    }
  }
}
const auto = encodeQr("ironcore://checkin/" + "A".repeat(32));
if (process.argv.includes("--dump")) {
  console.log(JSON.stringify(cases));
} else {
  console.log(`encoded ${cases.length} symbols; check-in payload -> version ${auto.version}-${auto.ecc}, mask ${auto.mask}, ${auto.size}x${auto.size}`);
}
