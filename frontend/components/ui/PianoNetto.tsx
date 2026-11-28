"use client";
import { useState } from "react";
import { Scale, Store as StoreIcon, Truck, ShoppingBag, AlertTriangle } from "lucide-react";
import {
  ModalitaOnline,
  PianoNettoNegozio,
  PianoNettoOpzione,
  QuickOptimizeResult,
} from "@/lib/api";

// Piano "1+1" con costi veri: un negozio o al massimo due, minimi d'ordine e
// costi di ritiro/consegna inclusi. Il secondo negozio si propone solo se il
// risparmio netto supera la soglia: e' la risposta onesta a "conviene
// dividere la spesa?". Ritiro e consegna arrivano gia' calcolati dal backend,
// quindi il cambio di modalita' e' immediato.

const eur = (v: number) => `${v.toFixed(2).replace(".", ",")} EUR`;

const MODALITA: Record<PianoNettoNegozio["modalita"], { label: string; Icon: typeof StoreIcon }> = {
  negozio: { label: "in negozio", Icon: StoreIcon },
  ritiro: { label: "spesa online con ritiro", Icon: ShoppingBag },
  consegna: { label: "spesa online con consegna", Icon: Truck },
};

function costoServizio(n: PianoNettoNegozio) {
  if (n.modalita === "negozio") return null;
  if (n.costo_servizio == null) return "costo di " + (n.modalita === "ritiro" ? "ritiro" : "consegna") + " non noto";
  if (n.costo_servizio === 0) return n.modalita === "ritiro" ? "ritiro gratuito" : "consegna gratuita";
  return `${n.modalita === "ritiro" ? "ritiro" : "consegna"} ${eur(n.costo_servizio)}`;
}

function Opzione({ titolo, piano, evidenziato }: { titolo: string; piano: PianoNettoOpzione; evidenziato: boolean }) {
  return (
    <div className={`rounded-xl border p-3 ${evidenziato ? "border-primary bg-primary-50/50" : "border-stone-200 bg-white"}`}>
      <div className="flex items-baseline justify-between gap-2">
        <p className="text-[12px] font-semibold uppercase tracking-wide text-stone-500">
          {titolo}
          {evidenziato && <span className="ml-2 normal-case tracking-normal text-primary">consigliato</span>}
        </p>
        <p className="text-base font-bold text-deep tnum">{eur(piano.totale)}</p>
      </div>
      <ul className="mt-1 flex flex-col gap-1.5">
        {piano.negozi.map((n) => {
          const { label, Icon } = MODALITA[n.modalita];
          const servizio = costoServizio(n);
          return (
            <li key={n.store_id} className="text-sm text-stone-700">
              <div className="flex items-start gap-2">
                <Icon size={15} className="text-primary shrink-0 mt-0.5" />
                <div className="flex-1 min-w-0">
                  <p>
                    <span className="font-semibold">{n.chain_name || n.store_name}</span>{" "}
                    <span className="text-stone-500">
                      - {label}, {n.voci.length} prodott{n.voci.length === 1 ? "o" : "i"}, {eur(n.prodotti)}
                    </span>
                  </p>
                  {(servizio || n.minimo != null) && (
                    <p className="text-[11px] text-stone-500">
                      {[servizio, n.minimo != null && n.modalita !== "negozio" ? `minimo d'ordine ${eur(n.minimo)}` : null]
                        .filter(Boolean)
                        .join(" - ")}
                    </p>
                  )}
                  {n.sotto_minimo && n.mancano_al_minimo != null && (
                    <p className="text-[11px] font-semibold text-amber-800">
                      Mancano {eur(n.mancano_al_minimo)} al minimo d'ordine
                    </p>
                  )}
                </div>
              </div>
            </li>
          );
        })}
      </ul>
      {piano.mancanti.length > 0 && (
        <p className="mt-2 text-[11px] text-stone-500">Non trovati in questo piano: {piano.mancanti.join(", ")}</p>
      )}
    </div>
  );
}

export default function PianoNetto({ result }: { result: QuickOptimizeResult }) {
  const [modalita, setModalita] = useState<ModalitaOnline>("ritiro");
  const piano = result.piano_netto?.[modalita];
  if (!piano || !piano.consigliato) return null;

  // Il cambio ritiro/consegna serve se in zona c'e' una spesa online, anche
  // quando nessuno dei due piani la usa (es. scartata per il minimo d'ordine).
  const haOnline =
    result.single_ranking.some((s) => s.is_online) ||
    [piano.singolo, piano.diviso].some((p) => p?.negozi.some((n) => n.is_online));

  return (
    <section className="rounded-card border border-primary/25 bg-white p-4 shadow-card flex flex-col gap-3">
      <div className="flex items-start gap-2">
        <Scale size={18} className="text-primary shrink-0 mt-0.5" />
        <div className="flex-1">
          <h2 className="text-sm font-bold text-deep">Dove conviene davvero</h2>
          <p className="text-sm text-deep">{piano.messaggio}</p>
        </div>
      </div>

      {haOnline && (
        <div className="flex gap-1 text-[12px]" role="group" aria-label="Spesa online">
          {(["ritiro", "consegna"] as ModalitaOnline[]).map((m) => (
            <button
              key={m}
              type="button"
              aria-pressed={modalita === m}
              onClick={() => setModalita(m)}
              className={`rounded-full border px-3 py-1 font-semibold ${
                modalita === m ? "border-primary bg-primary text-white" : "border-stone-200 text-stone-600"
              }`}
            >
              {m === "ritiro" ? "Ritiro in negozio" : "Consegna a casa"}
            </button>
          ))}
        </div>
      )}

      <div className="grid gap-2 sm:grid-cols-2">
        {piano.singolo && (
          <Opzione titolo="Un solo negozio" piano={piano.singolo} evidenziato={piano.consigliato === "singolo"} />
        )}
        {piano.diviso && (
          <Opzione
            titolo={`${piano.diviso.negozi.length} negozi`}
            piano={piano.diviso}
            evidenziato={piano.consigliato === "diviso"}
          />
        )}
      </div>

      {piano.risparmio_solo_prodotti && (
        <p className="text-[11px] text-amber-800 flex gap-1.5">
          <AlertTriangle size={13} className="shrink-0 mt-0.5" />
          Per alcune catene non conosciamo minimo e costo di ritiro o consegna: il confronto vale sui soli prodotti.
          Controlla sul sito della catena prima di ordinare.
        </p>
      )}
      <p className="text-[11px] text-stone-400">
        Un secondo negozio si propone solo se fa risparmiare almeno{" "}
        {piano.soglia_applicata != null ? eur(piano.soglia_applicata) : `${eur(piano.soglia_eur)} o il ${piano.soglia_pct}%`}{" "}
        netti, costi di ritiro o consegna inclusi. Minimi e tariffe dai siti ufficiali delle catene: possono cambiare.
      </p>
    </section>
  );
}
