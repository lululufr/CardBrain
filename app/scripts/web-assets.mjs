// Copies into public/ the files the web app serves itself rather than fetching them from a CDN:
// zxing's WebAssembly decoder, used by expo-camera to read QR codes in Safari. Run by `npm install` (postinstall).

import { copyFileSync, mkdirSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const app = join(dirname(fileURLToPath(import.meta.url)), '..');
// zxing-wasm as barcode-detector (expo-camera's QR polyfill) resolves it, so the decoder matches its JavaScript.
const fromDetector = createRequire(createRequire(join(app, 'package.json')).resolve('barcode-detector/ponyfill'));
const wasm = fromDetector.resolve('zxing-wasm/reader/zxing_reader.wasm');

mkdirSync(join(app, 'public'), { recursive: true });
copyFileSync(wasm, join(app, 'public', 'zxing_reader.wasm'));
console.log('public/zxing_reader.wasm <- ' + wasm);
