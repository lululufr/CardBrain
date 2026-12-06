// In the browser (Safari has no native BarcodeDetector), expo-camera reads QR codes with zxing, compiled to WebAssembly.
// zxing fetches its .wasm from the jsDelivr CDN by default: CardBrain serves its own copy instead
// (public/zxing_reader.wasm, copied from node_modules by scripts/web-assets.mjs).

import { prepareZXingModule } from 'barcode-detector/ponyfill';

const WASM_URL = `${process.env.EXPO_BASE_URL ?? ''}/zxing_reader.wasm`;

export function serveQrDecoderLocally() {
  prepareZXingModule({
    overrides: { locateFile: (path: string, prefix: string) => (path.endsWith('.wasm') ? WASM_URL : prefix + path) },
  });
}
