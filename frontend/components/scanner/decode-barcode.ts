import type { ReaderOptions } from "zxing-wasm/reader";

export const BARCODE_OPTIONS: ReaderOptions = {
  // UPC-E richiede espansione: il backend interpreta otto cifre come EAN-8.
  formats: ["EAN-13", "EAN-8", "UPC-A"],
  maxNumberOfSymbols: 1,
  eanAddOnSymbol: "Ignore",
  tryHarder: true,
};

let reader: Promise<typeof import("zxing-wasm/reader")> | undefined;

export async function decodeBarcodeFrame(frame: ImageData): Promise<string | null> {
  reader ??= import("zxing-wasm/reader").then((module) => {
    // Il motore resta nella stessa app: nessuna dipendenza dalla CDN a runtime.
    module.setZXingModuleOverrides({
      locateFile: (file, prefix) => file.endsWith(".wasm") ? "/scanner/zxing.wasm" : prefix + file,
    });
    return module;
  });
  const results = await (await reader).readBarcodesFromImageData(frame, BARCODE_OPTIONS);
  return results.find((result) => !result.error && /^\d+$/.test(result.text))?.text ?? null;
}
