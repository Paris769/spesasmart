"use client";

import { useEffect, useRef, useState } from "react";
import { createCameraSession } from "./camera-session";

export default function BarcodeCamera({ onDetected, disabled = false }: {
  onDetected: (barcode: string) => void;
  disabled?: boolean;
}) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const callbackRef = useRef(onDetected);
  callbackRef.current = onDetected;
  const [active, setActive] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (disabled) { setActive(false); return; }
    if (!active || !videoRef.current) return;
    let mounted = true;
    const session = createCameraSession(videoRef.current, {
      onDetected: (barcode) => { if (mounted) callbackRef.current(barcode); },
      onError: (message) => { if (mounted) setError(message); },
      onStop: () => { if (mounted) setActive(false); },
    });
    void session.start();
    return () => { mounted = false; session.stop(); };
  }, [active, disabled]);

  return (
    <div className="bg-white border-2 border-dashed border-gray-300 rounded-xl p-4 text-center">
      <p className="text-sm text-gray-600 mb-3">Inquadra il barcode oppure inseriscilo manualmente.</p>
      <video ref={videoRef} autoPlay muted playsInline aria-label="Inquadratura barcode"
        hidden={!active || disabled} className="w-full max-h-72 rounded-lg object-contain bg-black mb-3" />
      <button type="button" disabled={disabled}
        onClick={() => { setError(null); setActive((value) => !value); }}
        className="bg-primary text-white px-4 py-2 rounded-xl font-medium disabled:opacity-50">
        {active && !disabled ? "Arresta fotocamera" : "Avvia fotocamera"}
      </button>
      {error && <p role="alert" className="text-sm text-red-700 mt-3">{error}</p>}
      <p className="text-xs text-gray-500 mt-2">La fotocamera si arresta alla lettura e quando lasci questa scheda.</p>
    </div>
  );
}
