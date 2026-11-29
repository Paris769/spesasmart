"use client";
/**
 * Scheda del prodotto da Open Food Facts (base dati aperta, licenza ODbL):
 * Nutri-Score, NOVA, Eco-Score, additivi e allergeni, letti dal browser con il
 * solo codice a barre. Nessun dato dell'utente esce, nulla passa dal nostro
 * servizio e nulla viene copiato nella nostra base dati dei prezzi (la
 * licenza chiederebbe di renderla aperta): i dati restano separati e
 * attribuiti. I dati di Yuka non si usano.
 *
 * Buone maniere verso un servizio gratuito: una scheda letta resta nel
 * browser per 30 giorni (1 giorno se il prodotto non c'e').
 */
import { useEffect, useState } from "react";

const CAMPI =
  "code,product_name,product_name_it,brands,quantity,nutriscore_grade,nova_group,ecoscore_grade,additives_tags,allergens_tags";
const PREFISSO = "spesasmart.off.v1.";
const GIORNO = 24 * 60 * 60 * 1000;

interface Scheda {
  nutri: string | null;
  nova: number | null;
  eco: string | null;
  additivi: string[];
  allergeni: string[];
}

const ALLERGENI: Record<string, string> = {
  milk: "Latte", gluten: "Glutine", eggs: "Uova", nuts: "Frutta a guscio",
  peanuts: "Arachidi", soybeans: "Soia", fish: "Pesce", crustaceans: "Crostacei",
  molluscs: "Molluschi", celery: "Sedano", mustard: "Senape", "sesame-seeds": "Sesamo",
  "sulphur-dioxide-and-sulphites": "Solfiti", lupin: "Lupini",
};

const senzaLingua = (t: string) => t.slice(t.indexOf(":") + 1).toLowerCase();

function mappa(p: Record<string, unknown>): Scheda {
  const elenco = (v: unknown) => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);
  const voto = (v: unknown) => (typeof v === "string" && /^(a-plus|[a-f])$/.test(v) ? v : null);
  const nova = Number(p.nova_group);
  return {
    nutri: voto(p.nutriscore_grade),
    nova: nova >= 1 && nova <= 4 ? nova : null,
    eco: voto(p.ecoscore_grade),
    additivi: Array.from(new Set(elenco(p.additives_tags).map(senzaLingua)
      .filter((t) => /^e\d{3,4}/.test(t)).map((t) => t.toUpperCase()))),
    allergeni: Array.from(new Set(elenco(p.allergens_tags).map(senzaLingua)
      .map((t) => ALLERGENI[t] ?? t.replace(/-/g, " ")))),
  };
}

function leggiMemoria(codice: string): { scheda: Scheda | null } | undefined {
  try {
    const raw = localStorage.getItem(PREFISSO + codice);
    if (!raw) return undefined;
    const v = JSON.parse(raw) as { scade: number; scheda: Scheda | null };
    return v.scade > Date.now() ? { scheda: v.scheda } : undefined;
  } catch {
    return undefined;
  }
}

function scriviMemoria(codice: string, scheda: Scheda | null) {
  try {
    localStorage.setItem(PREFISSO + codice,
      JSON.stringify({ scade: Date.now() + (scheda ? 30 : 1) * GIORNO, scheda }));
  } catch { /* archivio pieno o bloccato: si rilegge la prossima volta */ }
}

const COLORI: Record<string, string> = {
  "a-plus": "bg-green-700", a: "bg-green-700", b: "bg-lime-500", c: "bg-yellow-400",
  d: "bg-orange-500", e: "bg-red-600", f: "bg-red-800",
};
const NOVA: Record<number, string> = {
  1: "non trasformato", 2: "ingrediente culinario", 3: "trasformato", 4: "ultra-trasformato",
};

function Voto({ etichetta, voto }: { etichetta: string; voto: string }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-xs text-stone-700">
      {etichetta}
      <span className={`${COLORI[voto] ?? "bg-stone-400"} text-white font-bold rounded px-1.5 py-0.5 uppercase`}>
        {voto === "a-plus" ? "A+" : voto}
      </span>
    </span>
  );
}

/** Scheda gia' importata dal nostro servizio (tabella product_facts). */
export interface FactsServizio {
  nutriscore_grade: string | null;
  nova_group: number | null;
  ecoscore_grade: string | null;
  allergens: string[];
  additives: string[];
}

function daServizio(f: FactsServizio): Scheda {
  return mappa({
    nutriscore_grade: f.nutriscore_grade,
    nova_group: f.nova_group,
    ecoscore_grade: f.ecoscore_grade,
    allergens_tags: f.allergens.map((a) => `en:${a}`),
    additives_tags: f.additives.map((a) => `en:${a.toLowerCase()}`),
  });
}

export default function SchedaOpenFoodFacts({
  barcode,
  iniziale,
}: {
  barcode: string | null | undefined;
  /** Se il servizio ha gia' la scheda, niente richiesta dal browser. */
  iniziale?: FactsServizio | null;
}) {
  const codice = (barcode || "").replace(/\D/g, "");
  const valido = /^\d{8,14}$/.test(codice);
  // Nell'archivio OFF gli allergeni sono quasi sempre vuoti: in quel caso la
  // scheda del servizio si mostra subito ma si completa dal browser.
  const completa = !!iniziale && iniziale.allergens.length > 0;
  const [stato, setStato] = useState<"attesa" | "ok" | "assente" | "errore">(iniziale ? "ok" : "attesa");
  const [scheda, setScheda] = useState<Scheda | null>(iniziale ? daServizio(iniziale) : null);

  useEffect(() => {
    if (!valido || completa) return;
    const memoria = leggiMemoria(codice);
    if (memoria) {
      if (!memoria.scheda && iniziale) return;
      setScheda(memoria.scheda);
      setStato(memoria.scheda ? "ok" : "assente");
      return;
    }
    const controllo = new AbortController();
    if (!iniziale) setStato("attesa");
    fetch(`https://world.openfoodfacts.org/api/v2/product/${codice}.json?fields=${CAMPI}&lc=it`,
      { signal: controllo.signal })
      .then((r) => (r.ok || r.status === 404 ? r.json() : Promise.reject(r.status)))
      .then((j: { status?: number; product?: Record<string, unknown> }) => {
        const s = j.status === 1 && j.product ? mappa(j.product) : null;
        scriviMemoria(codice, s);
        if (!s && iniziale) return; // si tiene la scheda del servizio
        setScheda(s);
        setStato(s ? "ok" : "assente");
      })
      .catch(() => { if (!controllo.signal.aborted && !iniziale) setStato("errore"); });
    return () => controllo.abort();
  }, [codice, valido, completa, iniziale]);

  if (!valido || stato === "attesa" || stato === "errore") return null;

  const link = `https://it.openfoodfacts.org/prodotto/${codice}`;
  const attribuzione = (
    <p className="text-[11px] text-stone-400">
      Dati prodotto:{" "}
      <a href={link} target="_blank" rel="noopener noreferrer" className="underline">Open Food Facts</a>{" "}
      (licenza ODbL).
    </p>
  );

  if (stato === "assente" || !scheda) {
    return (
      <section className="rounded-card border border-stone-200 bg-white p-4 flex flex-col gap-1">
        <p className="text-sm text-stone-600">Questo prodotto non e' ancora su Open Food Facts.</p>
        {attribuzione}
      </section>
    );
  }

  const vuota = !scheda.nutri && !scheda.nova && !scheda.eco && !scheda.additivi.length && !scheda.allergeni.length;
  return (
    <section className="rounded-card border border-stone-200 bg-white p-4 flex flex-col gap-2" aria-label="Scheda del prodotto">
      <h2 className="text-sm font-bold text-deep">Com'e' fatto</h2>
      {vuota && <p className="text-sm text-stone-600">Open Food Facts non ha ancora i punteggi di questo prodotto.</p>}
      {(scheda.nutri || scheda.nova || scheda.eco) && (
        <div className="flex flex-wrap gap-3">
          {scheda.nutri && <Voto etichetta="Nutri-Score" voto={scheda.nutri} />}
          {scheda.nova && (
            <span className="text-xs text-stone-700">NOVA {scheda.nova} – {NOVA[scheda.nova]}</span>
          )}
          {scheda.eco && <Voto etichetta="Eco-Score" voto={scheda.eco} />}
        </div>
      )}
      {scheda.allergeni.length > 0 && (
        <p className="text-sm text-stone-700"><span className="font-semibold">Allergeni:</span> {scheda.allergeni.join(", ")}</p>
      )}
      {scheda.additivi.length > 0 && (
        <p className="text-sm text-stone-700"><span className="font-semibold">Additivi:</span> {scheda.additivi.join(", ")}</p>
      )}
      <p className="text-[11px] text-stone-500">I punteggi sono un'informazione, non un consiglio medico.</p>
      {attribuzione}
    </section>
  );
}
