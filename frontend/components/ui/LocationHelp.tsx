"use client";
import { useEffect, useState } from "react";

// Istruzioni per sbloccare la posizione. Un sito non puo' concedersi il
// permesso da solo: lo puo' fare solo l'utente, e i passi cambiano da browser a
// browser. Si mostrano prima quelli del browser in uso, gli altri restano a
// portata di un tocco.

type Browser = "claude" | "iphone" | "iosAltri" | "android" | "edge" | "chrome" | "firefox" | "safari" | "altro";

const PASSI: Record<Exclude<Browser, "altro">, { titolo: string; passi: string[] }> = {
  claude: {
    titolo: "Browser integrato nell'app Claude",
    passi: [
      "Qui la posizione e' bloccata dall'app e non si puo' sbloccare.",
      "Scrivi il tuo indirizzo o CAP qui sopra, oppure apri SpesaSmart in Chrome, Edge o sul telefono.",
    ],
  },
  iphone: {
    titolo: "iPhone e iPad (Safari)",
    passi: [
      "Impostazioni > Privacy e sicurezza > Servizi di localizzazione: attiva Servizi di localizzazione.",
      "Nella stessa pagina tocca Siti web di Safari e scegli \"Mentre usi l'app\".",
      "Torna su SpesaSmart, tocca \"aA\" (o il pulsante menu della pagina) accanto all'indirizzo > Impostazioni sito web > Posizione > Consenti.",
      "Ricarica la pagina e premi \"Usa la mia posizione\".",
    ],
  },
  iosAltri: {
    titolo: "iPhone e iPad (Chrome, Firefox, Edge)",
    passi: [
      "Impostazioni > Privacy e sicurezza > Servizi di localizzazione: attiva Servizi di localizzazione.",
      "Impostazioni > Chrome (o Firefox, Edge) > Posizione: scegli \"Mentre usi l'app\".",
      "Ricarica la pagina, premi \"Usa la mia posizione\" e scegli Consenti.",
    ],
  },
  android: {
    titolo: "Android (Chrome)",
    passi: [
      "Apri le impostazioni rapide (scorri dall'alto) e attiva Posizione.",
      "In Chrome tocca l'icona a sinistra dell'indirizzo > Autorizzazioni > Posizione > Consenti.",
      "Se non compare: Chrome > menu ⋮ > Impostazioni > Impostazioni sito > Posizione, e togli SpesaSmart da \"Bloccati\".",
      "Se resta bloccata: Impostazioni del telefono > App > Chrome (o il browser che usi) > Autorizzazioni > Posizione > \"Consenti solo mentre l'app è in uso\".",
      "Ricarica la pagina e premi \"Usa la mia posizione\".",
    ],
  },
  edge: {
    titolo: "Microsoft Edge (PC e Mac)",
    passi: [
      "Clicca il lucchetto a sinistra dell'indirizzo > Autorizzazioni per questo sito > Posizione > Consenti.",
      "Se resta bloccata: Windows > Impostazioni > Privacy e sicurezza > Posizione, attiva \"Servizi di localizzazione\" e \"Consenti alle app desktop di accedere alla posizione\". Su Mac: Impostazioni di Sistema > Privacy e sicurezza > Servizi di localizzazione > Microsoft Edge.",
      "Ricarica la pagina e premi \"Usa la mia posizione\".",
    ],
  },
  chrome: {
    titolo: "Google Chrome (PC)",
    passi: [
      "Clicca l'icona a sinistra dell'indirizzo > Impostazioni sito > Posizione > Consenti.",
      "Se resta bloccata: Windows > Impostazioni > Privacy e sicurezza > Posizione, attiva \"Servizi di localizzazione\" e \"Consenti alle app desktop di accedere alla posizione\". Su Mac: Impostazioni di Sistema > Privacy e sicurezza > Servizi di localizzazione > Chrome.",
      "Ricarica la pagina e premi \"Usa la mia posizione\".",
    ],
  },
  firefox: {
    titolo: "Firefox",
    passi: [
      "Clicca l'icona a sinistra dell'indirizzo e togli il blocco su \"Accedere alla posizione\".",
      "Se resta bloccata: Windows > Impostazioni > Privacy e sicurezza > Posizione, attiva i servizi di localizzazione e l'accesso per le app desktop. Su Mac: Impostazioni di Sistema > Privacy e sicurezza > Servizi di localizzazione > Firefox.",
      "Ricarica la pagina, premi \"Usa la mia posizione\" e scegli Consenti.",
    ],
  },
  safari: {
    titolo: "Safari (Mac)",
    passi: [
      "Safari > Impostazioni > Siti web > Posizione: per SpesaSmart scegli Consenti.",
      "Se resta bloccata: Impostazioni di Sistema > Privacy e sicurezza > Servizi di localizzazione > Safari.",
      "Ricarica la pagina e premi \"Usa la mia posizione\".",
    ],
  },
};

function rileva(): Browser {
  const ua = navigator.userAgent;
  if (/\bClaude\//.test(ua)) return "claude";
  // Su iPhone ogni browser ha "iPhone" nello user agent, ma solo Safari ha
  // "aA" e i "Siti web di Safari"; l'iPad da iPadOS 13 si presenta come Mac.
  const ios = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  if (ios) return /CriOS|FxiOS|EdgiOS/.test(ua) ? "iosAltri" : "iphone";
  if (/Android/.test(ua)) return "android";
  if (/Edg\//.test(ua)) return "edge";
  if (/Firefox\//.test(ua)) return "firefox";
  if (/Chrome\//.test(ua)) return "chrome";
  if (/Safari\//.test(ua)) return "safari";
  return "altro";
}

export default function LocationHelp() {
  const [browser, setBrowser] = useState<Browser>("altro");
  const [tutti, setTutti] = useState(false);
  useEffect(() => setBrowser(rileva()), []);

  const primo = browser === "altro" ? null : browser;
  const altri = (Object.keys(PASSI) as (keyof typeof PASSI)[]).filter((b) => b !== primo);

  return (
    <div className="mt-2 bg-white border border-amber-200 rounded-lg px-3 py-2 text-[13px] text-stone-700">
      <p className="font-semibold text-amber-900">Come sbloccare la posizione</p>
      {primo && <Passi {...PASSI[primo]} />}
      <button
        onClick={() => setTutti((t) => !t)}
        className="mt-1 text-[12px] font-semibold text-primary hover:underline"
      >
        {tutti ? "Nascondi gli altri browser" : primo ? "Usi un altro browser o il telefono?" : "Scegli il tuo browser"}
      </button>
      {tutti && altri.map((b) => <Passi key={b} {...PASSI[b]} />)}
    </div>
  );
}

function Passi({ titolo, passi }: { titolo: string; passi: string[] }) {
  return (
    <div className="mt-2">
      <p className="text-[12px] font-semibold text-stone-800">{titolo}</p>
      <ol className="list-decimal pl-5 flex flex-col gap-0.5">
        {passi.map((p) => (
          <li key={p}>{p}</li>
        ))}
      </ol>
    </div>
  );
}
