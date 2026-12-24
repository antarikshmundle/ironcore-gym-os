/**
 * Render the app icons from src/app/icon.svg:   npm run icons
 *
 *   src/app/icon.png        512×512, rounded square (transparent corners)
 *   src/app/apple-icon.png  180×180, full-bleed square: iOS rounds the corners
 *                           itself and shows transparency as black
 *   src/app/favicon.ico     16, 32 and 48 px frames
 *
 * Next.js (App Router) turns these files into <link rel="icon">,
 * <link rel="apple-touch-icon"> and /favicon.ico automatically.
 *
 * Uses sharp (installed with Next.js), which renders SVG with librsvg. The
 * .ico container is written by hand: a 6-byte header, a 16-byte directory
 * entry per image, then the images as PNG (allowed in ICO since Windows Vista).
 */
import { readFile, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import sharp from "sharp";

const app = fileURLToPath(new URL("../src/app/", import.meta.url));
const svg = await readFile(`${app}icon.svg`, "utf8");

/** Render an SVG string to a square PNG of `size` pixels. */
const png = (source, size) =>
  sharp(Buffer.from(source), { density: Math.max(72, (72 * size) / 64) })
    .resize(size, size)
    .png({ compressionLevel: 9 })
    .toBuffer();

function ico(images) {
  const header = Buffer.alloc(6);
  header.writeUInt16LE(0, 0); // reserved
  header.writeUInt16LE(1, 2); // type: icon
  header.writeUInt16LE(images.length, 4);
  let offset = 6 + 16 * images.length;
  const entries = images.map(({ size, data }) => {
    const e = Buffer.alloc(16);
    e.writeUInt8(size >= 256 ? 0 : size, 0); // width (0 means 256)
    e.writeUInt8(size >= 256 ? 0 : size, 1); // height
    e.writeUInt8(0, 2); // palette colours: none
    e.writeUInt8(0, 3); // reserved
    e.writeUInt16LE(1, 4); // colour planes
    e.writeUInt16LE(32, 6); // bits per pixel
    e.writeUInt32LE(data.length, 8);
    e.writeUInt32LE(offset, 12);
    offset += data.length;
    return e;
  });
  return Buffer.concat([header, ...entries, ...images.map((i) => i.data)]);
}

// The Apple icon must be opaque and square: drop the rounded corners.
const fullBleed = svg.replace(/<rect width="64" height="64" rx="14"/, '<rect width="64" height="64"');
if (fullBleed === svg) throw new Error("icon.svg: background <rect> not found; update build-icons.mjs");

await writeFile(`${app}icon.png`, await png(svg, 512));
await writeFile(`${app}apple-icon.png`, await sharp(await png(fullBleed, 180)).flatten({ background: "#09090b" }).png().toBuffer());
const frames = await Promise.all([16, 32, 48].map(async (size) => ({ size, data: await png(svg, size) })));
await writeFile(`${app}favicon.ico`, ico(frames));

console.log("icons: icon.png 512, apple-icon.png 180, favicon.ico 16/32/48 written to src/app/");
