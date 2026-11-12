export const RECEIPT_ACCEPT = "image/jpeg,image/png,image/webp,application/pdf";
export const RECEIPT_FORMATS = "JPEG, PNG, WebP o PDF · max 10 MB";
export const MAX_RECEIPT_BYTES = 10 * 1024 * 1024;

export function receiptFileError(file: Pick<File, "name" | "type" | "size">): string | null {
  const type = file.type.toLowerCase();
  if (/\.(heic|heif)$/i.test(file.name) || /^image\/(heic|heif)(-sequence)?$/.test(type)) {
    return "HEIC/HEIF non supportato: converti la foto in JPEG, PNG o WebP prima di caricarla.";
  }
  if (!RECEIPT_ACCEPT.split(",").includes(type)) {
    return "Formato non supportato: carica JPEG, PNG, WebP o PDF.";
  }
  if (file.size > MAX_RECEIPT_BYTES) return "File troppo grande: il limite è 10 MB.";
  if (file.size === 0) return "Il file è vuoto: scegli un altro scontrino.";
  return null;
}
