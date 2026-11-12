import { decodeBarcodeFrame } from "./decode-barcode";

type Callbacks = {
  onDetected: (barcode: string) => void;
  onError: (message: string) => void;
  onStop: () => void;
};

function cameraError(error: unknown): string {
  const name = (error as { name?: string })?.name;
  if (name === "NotAllowedError" || name === "PermissionDeniedError") {
    return "Permesso fotocamera negato. Abilitalo nelle impostazioni del browser oppure inserisci il barcode manualmente.";
  }
  if (name === "NotFoundError" || name === "DevicesNotFoundError") {
    return "Nessuna fotocamera trovata. Inserisci il barcode manualmente.";
  }
  if (name === "NotReadableError" || name === "TrackStartError") {
    return "Fotocamera occupata o non disponibile. Chiudi le altre app oppure inserisci il barcode manualmente.";
  }
  return "Impossibile usare la fotocamera. Riprova oppure inserisci il barcode manualmente.";
}

export function createCameraSession(
  video: HTMLVideoElement,
  callbacks: Callbacks,
  decode: (frame: ImageData) => Promise<string | null> = decodeBarcodeFrame,
) {
  let stream: MediaStream | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;
  let started = false;
  const canvas = document.createElement("canvas");
  const context = canvas.getContext("2d", { willReadFrequently: true });

  const onHidden = () => { if (document.hidden) stop(); };
  const stop = () => {
    if (stopped) return;
    stopped = true;
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", onHidden);
    window.removeEventListener("pagehide", stop);
    stream?.getTracks().forEach((track) => {
      track.removeEventListener("ended", stop);
      track.stop();
    });
    stream = null;
    video.pause();
    video.srcObject = null;
    callbacks.onStop();
  };
  const fail = (error: unknown) => {
    if (stopped) return;
    stop();
    callbacks.onError(cameraError(error));
  };

  const scanFrame = async () => {
    if (stopped) return;
    try {
      if (video.readyState >= 2 && video.videoWidth && video.videoHeight && context) {
        const scale = Math.min(1, 1280 / video.videoWidth);
        canvas.width = Math.round(video.videoWidth * scale);
        canvas.height = Math.round(video.videoHeight * scale);
        context.drawImage(video, 0, 0, canvas.width, canvas.height);
        const barcode = await decode(context.getImageData(0, 0, canvas.width, canvas.height));
        if (stopped) return;
        if (barcode) {
          // Una sola ricerca per avvio, anche se il codice resta nell'inquadratura.
          stop();
          callbacks.onDetected(barcode);
          return;
        }
      }
      if (!stopped) timer = setTimeout(scanFrame, 200);
    } catch (error) {
      fail(error);
    }
  };

  const start = async () => {
    if (started || stopped) return;
    started = true;
    document.addEventListener("visibilitychange", onHidden);
    window.addEventListener("pagehide", stop);
    if (document.hidden) return stop();
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia || !context) {
      stop();
      callbacks.onError("Fotocamera non disponibile: usa HTTPS e un browser aggiornato oppure inserisci il barcode manualmente.");
      return;
    }
    try {
      const acquired = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 }, height: { ideal: 720 } },
      });
      // Il permesso può arrivare dopo il cambio tab o lo smontaggio.
      if (stopped) {
        acquired.getTracks().forEach((track) => track.stop());
        return;
      }
      stream = acquired;
      stream.getTracks().forEach((track) => track.addEventListener("ended", stop));
      video.srcObject = stream;
      await video.play();
      await scanFrame();
    } catch (error) {
      fail(error);
    }
  };

  return { start, stop };
}
