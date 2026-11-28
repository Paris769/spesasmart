"use client";
import { useEffect, useMemo, useState } from "react";
import { QuickOptimizeResult, outbound, sendPlanToExtension } from "@/lib/api";
import { RETAIL_SERVICE_CONFIG, minSpendLabel } from "@/lib/retailServices";
import {
  condizioneDichiarata,
  confrontoMisto,
  parseOrigine,
} from "@/lib/priceOrigin";
import OrigineBadge from "@/components/ui/OrigineBadge";
import AvvisoConfrontoMisto from "@/components/ui/AvvisoConfrontoMisto";
import {
  ArrowRight,
  Check,
  ExternalLink,
  LogIn,
  PackageCheck,
  ShieldCheck,
  ShoppingBag,
  Split,
  Store as StoreIcon,
  Truck,
  Handshake,
  Clock,
  AlertTriangle,
  CreditCard,
  Info,
} from "lucide-react";

type FulfillmentMode = "delivery" | "pickup" | "courier_pickup";
type StrategyMode = "single" | "multi";

type PlanStore = {
  key: string;
  chain_name: string;
  chain_slug?: string | null;
  shop_url: string | null;
  has_delivery?: boolean;
  has_click_collect?: boolean;
  total: number;
  /** Avviso del backend quando il totale di questo negozio somma prezzi di
   *  natura diversa. */
  avviso?: string | null;
  items: {
    key: string;
    label: string;
    product_name: string;
    price: number;
    quantity: number;
    product_url: string | null;
    /** "exact" = prodotto ancorato dall'utente, "text" = match testuale automatico. */
    match_type?: "exact" | "text";
    matched_product_name?: string;
    in_stock?: boolean | null;
    /** Provenienza della singola voce, dichiarata dal backend. */
    origine?: string | null;
    origine_label?: string | null;
  }[];
};

function buildPlans(result: QuickOptimizeResult) {
  const single: PlanStore[] = result.best_single
    ? [
        {
          key: "single-" + result.best_single.store_id,
          chain_name: result.best_single.chain_name,
          chain_slug: result.best_single.chain_slug,
          shop_url: result.best_single.shop_url,
          has_delivery: result.best_single.has_delivery,
          has_click_collect: result.best_single.has_click_collect,
          total: result.best_single.total,
          avviso: result.best_single.avviso,
          items: result.best_single.items.map((it, i) => ({
            key: `s-${i}`,
            label: it.query,
            product_name: it.product_name,
            price: it.price,
            quantity: it.quantity,
            product_url: it.product_url,
            match_type: it.match_type,
            matched_product_name: it.matched_product_name,
            in_stock: it.in_stock,
            origine: it.origine,
            origine_label: it.origine_label,
          })),
        },
      ]
    : [];

  const multi: PlanStore[] = (result.multi_store?.stores || []).map((s, si) => ({
    key: "multi-" + s.store_id,
    chain_name: s.chain_name,
    chain_slug: s.chain_slug,
    shop_url: s.shop_url,
    has_delivery: s.has_delivery,
    has_click_collect: s.has_click_collect,
    total: s.subtotal,
    avviso: s.avviso,
    items: s.items.map((it, i) => ({
      key: `m-${si}-${i}`,
      label: it.query,
      product_name: it.product_name,
      price: it.price,
      quantity: it.quantity,
      product_url: it.product_url,
      match_type: it.match_type,
      matched_product_name: it.matched_product_name,
      in_stock: it.in_stock,
      origine: it.origine,
      origine_label: it.origine_label,
    })),
  }));

  return { single, multi };
}

function serviceLabel(service: FulfillmentMode) {
  if (service === "delivery") return "consegna a casa";
  if (service === "pickup") return "ritiro in negozio";
  return "ritiro con incaricato";
}

function chainConfig(slug?: string | null) {
  return RETAIL_SERVICE_CONFIG.find((c) => c.chainSlug === slug);
}

function serviceMinimum(store: PlanStore, service: FulfillmentMode) {
  const cfg = chainConfig(store.chain_slug);
  if (!cfg) return "minimo da confermare";
  if (service === "delivery") return minSpendLabel(cfg.deliveryMin);
  if (service === "pickup") return minSpendLabel(cfg.pickupMin);
  return cfg.pickupDelegate.enabled ? "costo incaricato da stimare" : "non configurato";
}

function supportsService(store: PlanStore, service: FulfillmentMode) {
  if (service === "delivery") return store.has_delivery !== false;
  if (service === "pickup") return store.has_click_collect !== false;
  return chainConfig(store.chain_slug)?.pickupDelegate.enabled === true;
}

export default function PurchasePlan({ result }: { result: QuickOptimizeResult }) {
  const { single, multi } = useMemo(() => buildPlans(result), [result]);
  // Con il piano netto la divisione la propone PianoNetto, con minimi e costi
  // di ritiro/consegna: la divisione golosa qui sotto li ignora e mostrerebbe
  // un risparmio che la stessa pagina ha appena detto di non valere.
  const hasMulti =
    !result.piano_netto && (result.multi_store?.savings_vs_single || 0) > 0 && multi.length > 0;

  // Confronto misto, calcolato sulle voci dei piani che l'utente VEDE qui:
  // sono le stesse voci che compongono i due totali messi a confronto da
  // `savings_vs_single`. Non si classifica niente (l'origine la dichiara il
  // backend), si decide solo se la frase serve in questo punto: un avviso
  // sempre presente diventa invisibile e non protegge nessuno.
  // Quando il multi-negozio non c'e' (hasMulti false) le sue voci non sono
  // sullo schermo e non entrano in nessun confronto: includerle allargava
  // l'insieme oltre quello che l'utente VEDE e faceva comparire l'avviso su
  // una pagina dove non c'era niente di misto da avvisare. Un avviso che
  // scatta troppo spesso diventa invisibile e non protegge piu' nessuno.
  const confrontoMistoVisibile = useMemo(
    () =>
      confrontoMisto(
        (hasMulti ? [...single, ...multi] : single).flatMap((s) =>
          s.items.map((it) => parseOrigine(it.origine))
        )
      ),
    [single, multi, hasMulti]
  );

  const [fulfillment, setFulfillment] = useState<FulfillmentMode | null>(null);
  const [mode, setMode] = useState<StrategyMode | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [done, setDone] = useState<Set<string>>(new Set());
  // Stato invio piano all'estensione auto-carrello, per negozio:
  // "sent" = inviato, "ack" = presa in carico, "noext" = estensione non rilevata.
  const [extState, setExtState] = useState<Record<string, "sent" | "ack" | "noext">>({});

  // Le chiavi degli item sono per indice (s-0, m-0-1): dopo un ricalcolo del
  // piano spunte e conferme del result precedente vanno azzerate.
  useEffect(() => {
    setFulfillment(null);
    setMode(null);
    setConfirmed(false);
    setDone(new Set());
    setExtState({});
  }, [result]);

  // Ascolta l'ACK dell'estensione (bridge sulla stessa origine).
  useEffect(() => {
    const onMsg = (e: MessageEvent) => {
      if (e.source !== window || e.origin !== window.location.origin) return;
      if (e.data?.source === "spesasmart-ext" && e.data.type === "CART_PLAN_ACK") {
        setExtState((prev) => {
          const next = { ...prev };
          for (const k in next) if (next[k] === "sent") next[k] = "ack";
          return next;
        });
      }
    };
    window.addEventListener("message", onMsg);
    return () => window.removeEventListener("message", onMsg);
  }, []);

  if (!single.length) return null;

  const stores = mode === "single" ? single : mode === "multi" ? multi : [];
  const allItems = stores.flatMap((s) => s.items);
  const doneCount = allItems.filter((it) => done.has(it.key)).length;
  const progress = allItems.length ? Math.round((doneCount / allItems.length) * 100) : 0;
  const unsupportedStores = fulfillment
    ? stores.filter((store) => !supportsService(store, fulfillment))
    : [];
  // Offerta Esselunga per l'auto-carrello (pilota): la cerchiamo nel ranking
  // completo, così il pulsante compare anche quando Esselunga non è il negozio
  // vincente del piano. Se è già mostrata come card, il suo pulsante basta.
  const esselungaRanked = result.single_ranking?.find((s) => s.chain_slug === "esselunga");
  const esselungaShownAsStore = stores.some((s) => s.chain_slug === "esselunga");
  const stepLabel = !fulfillment
    ? "Passo 1 di 3"
    : mode === null
    ? "Passo 2 di 3"
    : confirmed
    ? "Passo 3 di 3"
    : "Passo 3 di 3";

  const toggle = (k: string) =>
    setDone((prev) => {
      const n = new Set(prev);
      n.has(k) ? n.delete(k) : n.add(k);
      return n;
    });

  const resetPlan = () => {
    setMode(null);
    setConfirmed(false);
    setDone(new Set());
  };

  // Invia il piano del negozio all'estensione auto-carrello. Se entro 1.5s non
  // arriva l'ACK, segnala che l'estensione non è installata.
  const fillCart = (s: PlanStore) => {
    setExtState((p) => ({ ...p, [s.key]: "sent" }));
    sendPlanToExtension({
      chain_slug: s.chain_slug,
      chain_name: s.chain_name,
      items: s.items
        .filter((it) => it.product_url)
        .map((it) => ({
          product_name: it.product_name,
          product_url: it.product_url,
          quantity: it.quantity,
        })),
    });
    window.setTimeout(() => {
      setExtState((prev) => (prev[s.key] === "sent" ? { ...prev, [s.key]: "noext" } : prev));
    }, 1500);
  };

  // Invia all'estensione l'offerta Esselunga presa dal ranking (quando Esselunga
  // non è una card del piano ma è comunque disponibile).
  const fillEsselungaRanked = () => {
    if (!esselungaRanked) return;
    const key = "esselunga-ranked";
    setExtState((p) => ({ ...p, [key]: "sent" }));
    sendPlanToExtension({
      chain_slug: "esselunga",
      chain_name: esselungaRanked.chain_name,
      items: esselungaRanked.items
        .filter((it) => it.product_url)
        .map((it) => ({
          product_name: it.product_name,
          product_url: it.product_url,
          quantity: it.quantity,
        })),
    });
    window.setTimeout(() => {
      setExtState((prev) => (prev[key] === "sent" ? { ...prev, [key]: "noext" } : prev));
    }, 1500);
  };

  return (
    <div className="rounded-card border-2 border-primary/40 bg-white shadow-best ring-1 ring-primary/10 overflow-hidden flex flex-col">
      <div className="bg-hero-grad text-white px-4 py-3 relative overflow-hidden">
        <div className="absolute inset-0 bg-mesh opacity-60" aria-hidden />
        <div className="relative flex items-center gap-2.5">
          <div className="w-9 h-9 rounded-full bg-white/20 grid place-items-center shrink-0">
            <ShoppingBag size={18} className="text-white" />
          </div>
          <div>
            <p className="font-bold leading-tight flex items-center gap-2">
              Fai la spesa ora
              <span className="text-[10px] font-bold uppercase tracking-wide bg-white/25 px-1.5 py-0.5 rounded-pill">
                {stepLabel}
              </span>
            </p>
            <p className="text-[12px] text-white/85">
              Scegli consegna o ritiro, conferma i prodotti e completa sul sito ufficiale
            </p>
          </div>
        </div>
      </div>

      <div className="p-4 flex flex-col gap-3">
        <div className="rounded-xl border border-stone-200 bg-surface px-3 py-2 text-[12px] text-stone-600 flex items-start gap-2">
          <Clock size={14} className="text-primary shrink-0 mt-0.5" />
          <p>
            Prima scegli il servizio, poi il piano negozio. Dopo la conferma apri il sito ufficiale, fai login e usa i pulsanti prodotto per costruire il carrello.
          </p>
        </div>

        {/* Avviso di confronto misto, UN solo posto per tutta l'app: questo
            componente e' il piano carrello di /lista, /agente e del box
            assistente. Il totale "tutto da una catena" puo' essere un importo
            e-commerce e lo split una somma di offerte valide solo in negozio e
            solo questa settimana: la differenza fra i due non e' un risparmio
            garantito. Condizione sulle voci mostrate, testo quello del
            backend quando lo manda (una sola frase in tutta l'app). */}
        {confrontoMistoVisibile && <AvvisoConfrontoMisto testo={result.avviso} />}

        <div className="grid grid-cols-3 gap-2">
          <button
            onClick={() => {
              setFulfillment("delivery");
              setConfirmed(false);
            }}
            className={`text-left rounded-btn border p-3 flex items-center gap-2 transition active:scale-[0.99] ${
              fulfillment === "delivery"
                ? "border-primary bg-primary-50 text-deep"
                : "border-stone-200 bg-white text-stone-600"
            }`}
          >
            <Truck size={18} className="text-primary shrink-0" />
            <span className="text-sm font-semibold">Consegna a casa</span>
          </button>
          <button
            onClick={() => {
              setFulfillment("pickup");
              setConfirmed(false);
            }}
            className={`text-left rounded-btn border p-3 flex items-center gap-2 transition active:scale-[0.99] ${
              fulfillment === "pickup"
                ? "border-primary bg-primary-50 text-deep"
                : "border-stone-200 bg-white text-stone-600"
            }`}
          >
            <PackageCheck size={18} className="text-primary shrink-0" />
            <span className="text-sm font-semibold">Ritiro in negozio</span>
          </button>
          <button
            onClick={() => {
              setFulfillment("courier_pickup");
              setConfirmed(false);
            }}
            className={`text-left rounded-btn border p-3 flex items-center gap-2 transition active:scale-[0.99] ${
              fulfillment === "courier_pickup"
                ? "border-primary bg-primary-50 text-deep"
                : "border-stone-200 bg-white text-stone-600"
            }`}
          >
            <Handshake size={18} className="text-primary shrink-0" />
            <span className="text-sm font-semibold">Ritiro incaricato</span>
          </button>
        </div>

        {fulfillment && mode === null && (
          <div className="flex flex-col gap-2">
            <div className="rounded-xl border border-primary/20 bg-primary-50 px-3 py-2 text-[12px] text-primary-700">
              Servizio scelto: <strong>{serviceLabel(fulfillment)}</strong>. Ora scegli se comprare tutto da una catena o dividere la spesa per risparmiare.
            </div>
            <button
              onClick={() => {
                setMode("single");
                setConfirmed(false);
              }}
              className="text-left rounded-btn border border-primary/30 bg-primary-50 p-3 flex items-center gap-3 active:scale-[0.99] transition"
            >
              <StoreIcon size={20} className="text-primary shrink-0" />
              <div className="flex-1">
                <p className="font-semibold text-deep text-sm">Tutto da {single[0].chain_name}</p>
                <p className="text-[12px] text-stone-500">Un solo negozio, piu comodo</p>
              </div>
              <span className="font-bold text-deep tnum">EUR {single[0].total.toFixed(2)}</span>
            </button>

            {hasMulti && (
              <button
                onClick={() => {
                  setMode("multi");
                  setConfirmed(false);
                }}
                className="text-left rounded-btn border border-blue-300 bg-blue-50 p-3 flex items-center gap-3 active:scale-[0.99] transition"
              >
                <Split size={20} className="text-blue-600 shrink-0" />
                <div className="flex-1">
                  <p className="font-semibold text-deep text-sm">Dividi su {multi.length} negozi</p>
                  <p className="text-[12px] text-accent font-medium">
                    Risparmi EUR {result.multi_store.savings_vs_single.toFixed(2)}
                  </p>
                </div>
                <span className="font-bold text-deep tnum">EUR {result.multi_store.total.toFixed(2)}</span>
              </button>
            )}
          </div>
        )}

        {!fulfillment && (
          <p className="text-[12px] text-stone-500 bg-surface border border-stone-200 rounded-xl p-3">
            Scegli prima consegna, ritiro in negozio o ritiro tramite incaricato.
          </p>
        )}

        {fulfillment && mode !== null && (
          <div className="flex flex-col gap-3">
            <div>
              <div className="flex items-center justify-between text-[12px] text-stone-500 mb-1">
                <span>
                  {doneCount}/{allItems.length} aggiunti al carrello
                </span>
                <button onClick={resetPlan} className="text-primary font-medium">
                  Cambia
                </button>
              </div>
              <div className="h-2 rounded-pill bg-stone-200 overflow-hidden">
                <div className="h-full bg-primary transition-all" style={{ width: `${progress}%` }} />
              </div>
            </div>

            <div className="rounded-xl border border-stone-200 bg-surface p-3 flex flex-col gap-2">
              <div className="flex items-center gap-2 text-sm font-semibold text-deep">
                <LogIn size={16} className="text-primary" />
                Conferma e accedi al sito del supermercato
              </div>
              <p className="text-[12px] text-stone-500">
                Dopo la conferma, fai login sul sito ufficiale del supermercato. Poi usa i pulsanti prodotto: l'agente apre le schede corrette, ti guida nell'inserimento e tiene il conto di cosa e gia nel carrello. SpesaSmart non legge password, non salva credenziali e non paga.
              </p>
              {!confirmed ? (
                <button
                  onClick={() => setConfirmed(true)}
                  className="inline-flex items-center justify-center gap-2 bg-secondary text-white px-4 py-2.5 rounded-xl text-sm font-bold active:scale-[0.99] transition"
                >
                  <Check size={17} /> Confermo prodotti e preferisco {serviceLabel(fulfillment)}
                </button>
              ) : (
                <div className="text-[12px] text-green-700 bg-green-50 border border-green-200 rounded-xl p-2">
                  Prodotti confermati. Apri il sito, fai login e poi premi Inserisci sui prodotti: l'agente ti guida uno alla volta fino al carrello.
                </div>
              )}
            </div>

            {unsupportedStores.length > 0 && (
              <p className="text-[12px] text-amber-700 bg-amber-50 border border-amber-200 rounded-xl p-3 flex gap-2">
                <AlertTriangle size={14} className="shrink-0 mt-0.5" />
                <span>Alcuni negozi potrebbero non supportare {serviceLabel(fulfillment)}. Verifica il servizio sul sito ufficiale prima di confermare l'ordine.</span>
              </p>
            )}

            {stores.map((s) => (
              <div key={s.key} className="rounded-btn border border-stone-200 overflow-hidden">
                <div className="flex items-center justify-between px-3 py-2 bg-surface gap-2">
                  <div>
                    <span className="text-sm font-semibold text-deep">{s.chain_name}</span>
                    <p className="text-[11px] text-stone-500">
                      {supportsService(s, fulfillment)
                        ? `${serviceLabel(fulfillment)} disponibile o da confermare sul sito`
                        : `${serviceLabel(fulfillment)} da verificare sul sito`}
                    </p>
                  </div>
                  <span className="text-sm font-bold tnum">EUR {s.total.toFixed(2)}</span>
                </div>
                {fulfillment && (
                  <p className="px-3 pb-2 -mt-1 text-[11px] text-stone-500 bg-surface">
                    Soglia: {serviceMinimum(s, fulfillment)}
                    {fulfillment === "courier_pickup" && " - incaricato esterno da prenotare separatamente"}
                  </p>
                )}
                {/* Il totale di QUESTO negozio somma prezzi di natura diversa:
                    lo dice il backend, non lo ricalcoliamo qui. */}
                {s.avviso && (
                  <p className="mx-3 mb-2 flex gap-1.5 rounded-xl border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-900">
                    <Info size={13} className="mt-0.5 shrink-0" />
                    <span>{s.avviso}</span>
                  </p>
                )}
                {/* Flusso rapido: un click = un prodotto. Apre il prossimo non
                    inserito e lo spunta (la spunta e' reversibile dalla lista
                    sotto). Un'apertura per gesto utente = niente blocco popup. */}
                {confirmed &&
                  (() => {
                    const openable = s.items.filter((it) => it.product_url);
                    const next = openable.find((it) => !done.has(it.key));
                    const storeDone = openable.filter((it) => done.has(it.key)).length;
                    if (!openable.length) return null;
                    return next ? (
                      <button
                        onClick={() => {
                          window.open(
                            outbound(next.product_url, s.chain_slug),
                            "_blank",
                            "noopener"
                          );
                          toggle(next.key);
                        }}
                        className="mx-3 mb-2 flex items-center justify-center gap-2 bg-secondary text-white text-sm font-bold px-3 py-2.5 rounded-xl active:scale-[0.99] transition"
                      >
                        <ArrowRight size={16} />
                        <span className="truncate">
                          Inserisci il prossimo: {next.product_name.slice(0, 34)}
                          {next.product_name.length > 34 ? "…" : ""}
                        </span>
                        <span className="shrink-0 tnum">
                          ({storeDone + 1}/{openable.length})
                        </span>
                      </button>
                    ) : (
                      <p className="mx-3 mb-2 text-[12px] text-green-700 bg-green-50 border border-green-200 rounded-xl px-3 py-2">
                        ✓ Tutti i prodotti aperti: controlla il carrello sul sito e vai al
                        checkout.
                      </p>
                    );
                  })()}
                <ul className="divide-y divide-stone-100">
                  {s.items.map((it) => {
                    const isDone = done.has(it.key);
                    return (
                      <li key={it.key} className="flex items-center gap-2 px-3 py-2">
                        <button
                          onClick={() => toggle(it.key)}
                          aria-label="Segna aggiunto"
                          className={`w-6 h-6 rounded-md border-2 grid place-items-center shrink-0 transition ${
                            isDone ? "bg-primary border-primary text-white" : "border-stone-300 text-transparent"
                          }`}
                        >
                          <Check size={15} strokeWidth={3} />
                        </button>
                        <div className="flex-1 min-w-0">
                          <p className={`text-sm leading-snug ${isDone ? "line-through text-stone-400" : "text-stone-800"}`}>
                            {it.product_name}
                          </p>
                          <p className="text-[11px] text-stone-400">richiesta: {it.label}</p>
                          {it.match_type === "exact" && (
                            <span
                              className="mt-0.5 inline-flex items-center gap-1 rounded-pill border border-green-200 bg-green-50 px-1.5 py-0.5 text-[10px] font-bold text-green-700"
                              title="Corrisponde al prodotto reale che hai scelto: prezzo confrontato in modo esatto."
                            >
                              <Check size={10} strokeWidth={3} /> prodotto scelto
                            </span>
                          )}
                          {it.match_type === "text" && (
                            <span
                              className="mt-0.5 inline-flex items-center gap-1 rounded-pill border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-bold text-amber-700 max-w-full"
                              title={`Match automatico su "${it.matched_product_name || it.product_name}". Per un confronto sicuro torna alla lista e scegli il prodotto reale.`}
                            >
                              <AlertTriangle size={10} className="shrink-0" />
                              <span className="truncate">
                                match automatico{it.matched_product_name ? `: ${it.matched_product_name}` : ""}
                              </span>
                            </span>
                          )}
                          {it.in_stock === false && (
                            <span
                              className="mt-0.5 ml-1 inline-flex items-center gap-1 rounded-pill border border-red-200 bg-red-50 px-1.5 py-0.5 text-[10px] font-bold text-red-700"
                              title="Al momento risulta esaurito in questo negozio: potrebbe non essere aggiungibile al carrello."
                            >
                              esaurito
                            </span>
                          )}
                          {/* Provenienza della voce: sta nella colonna larga,
                              a capo sotto gli altri badge, cosi' il prezzo a
                              destra non si sposta mai. Label completa del
                              backend: su un volantino la data di scadenza e'
                              il pezzo d'informazione che tiene in piedi il
                              totale. */}
                          {parseOrigine(it.origine) && (
                            <span className="mt-0.5 flex">
                              <OrigineBadge
                                origine={parseOrigine(it.origine)}
                                label={it.origine_label}
                              />
                            </span>
                          )}
                          {/* La condizione dichiarata dal backend (oggi solo
                              la carta fedelta') in chiaro: dentro il badge e'
                              text-[10px] + truncate e su telefono si taglia
                              proprio sulla coda, cioe' sulla condizione. E'
                              la lista con cui si va in cassa: chi non ha la
                              carta deve saperlo prima, non dopo. */}
                          {condizioneDichiarata(it.origine_label) && (
                            <p className="mt-0.5 flex items-start gap-1 text-[11px] font-medium leading-snug text-stone-700">
                              <CreditCard size={11} className="mt-0.5 shrink-0" />
                              <span>
                                vale solo {condizioneDichiarata(it.origine_label)}
                              </span>
                            </p>
                          )}
                        </div>
                        <span className="text-sm font-semibold tnum shrink-0">EUR {it.price.toFixed(2)}</span>
                        {it.product_url ? (
                          <a
                            href={outbound(it.product_url, s.chain_slug)}
                            target="_blank"
                            rel="noopener noreferrer"
                            className={`shrink-0 inline-flex items-center gap-1 text-[12px] px-2.5 py-1 rounded-btn font-medium active:scale-95 ${
                              confirmed ? "bg-primary text-white" : "bg-stone-200 text-stone-500 pointer-events-none"
                            }`}
                            aria-disabled={!confirmed}
                            title={confirmed ? "Apri prodotto e aggiungilo al carrello" : "Conferma prima prodotti e servizio"}
                          >
                            {confirmed ? "Inserisci" : "Conferma"} <ExternalLink size={12} />
                          </a>
                        ) : (
                          s.shop_url && (
                            <a
                              href={outbound(s.shop_url, s.chain_slug)}
                              target="_blank"
                              rel="noopener noreferrer"
                              className={`shrink-0 text-[12px] underline ${confirmed ? "text-primary" : "text-stone-400 pointer-events-none"}`}
                              aria-disabled={!confirmed}
                            >
                              Cerca
                            </a>
                          )
                        )}
                      </li>
                    );
                  })}
                </ul>
                {s.shop_url && (
                  <a
                    href={outbound(s.shop_url, s.chain_slug)}
                    target="_blank"
                    rel="noopener noreferrer"
                    className={`flex items-center justify-center gap-1.5 text-sm font-semibold py-2.5 transition active:scale-[0.99] ${
                      confirmed ? "bg-primary text-white hover:bg-primary-700" : "bg-stone-200 text-stone-500 pointer-events-none"
                    }`}
                    aria-disabled={!confirmed}
                  >
                    Accedi e avvia carrello {s.chain_name} <ArrowRight size={15} />
                  </a>
                )}

                {/* Riempimento automatico via estensione (pilota: Esselunga).
                    Le credenziali le hai inserite TU sul sito: l'estensione
                    agisce sulla tua sessione, non le legge né le salva. */}
                {confirmed && s.chain_slug === "esselunga" && (
                  <div className="border-t border-stone-100">
                    <button
                      onClick={() => fillCart(s)}
                      className="w-full flex items-center justify-center gap-1.5 bg-deep text-white text-sm font-semibold py-2.5 active:scale-[0.99] transition"
                    >
                      🧩 Riempi il carrello automaticamente
                    </button>
                    {extState[s.key] === "sent" && (
                      <p className="px-3 py-2 text-[12px] text-stone-500 bg-surface">Invio all&apos;estensione…</p>
                    )}
                    {extState[s.key] === "ack" && (
                      <p className="px-3 py-2 text-[12px] text-green-700 bg-green-50">
                        Inviato: sto aggiungendo i prodotti nella tua sessione {s.chain_name}. Apri l&apos;icona
                        dell&apos;estensione per il progresso. Il pagamento resta a te.
                      </p>
                    )}
                    {extState[s.key] === "noext" && (
                      <p className="px-3 py-2 text-[12px] text-amber-700 bg-amber-50">
                        Estensione non rilevata: installa l&apos;estensione SpesaSmart per il riempimento
                        automatico, oppure usa &quot;Inserisci&quot; qui sopra.
                      </p>
                    )}
                  </div>
                )}
              </div>
            ))}

            {/* Auto-carrello Esselunga anche quando non è il negozio del piano:
                usa i prezzi Esselunga dal ranking. Pilota. */}
            {confirmed && esselungaRanked && !esselungaShownAsStore && (
              <div className="rounded-btn border-2 border-primary/40 overflow-hidden">
                <div className="flex items-center justify-between px-3 py-2 bg-surface">
                  <span className="text-sm font-semibold text-deep">
                    {esselungaRanked.chain_name}{" "}
                    <span className="text-[11px] font-normal text-stone-400">
                      (pilota auto-carrello)
                    </span>
                  </span>
                  <span className="text-sm font-bold tnum">€{esselungaRanked.total.toFixed(2)}</span>
                </div>
                <button
                  onClick={fillEsselungaRanked}
                  className="w-full flex items-center justify-center gap-1.5 bg-deep text-white text-sm font-semibold py-2.5 active:scale-[0.99] transition"
                >
                  🧩 Riempi il carrello su Esselunga automaticamente
                </button>
                {extState["esselunga-ranked"] === "sent" && (
                  <p className="px-3 py-2 text-[12px] text-stone-500 bg-surface">Invio all&apos;estensione…</p>
                )}
                {extState["esselunga-ranked"] === "ack" && (
                  <p className="px-3 py-2 text-[12px] text-green-700 bg-green-50">
                    Inviato: sto aggiungendo i prodotti nella tua sessione Esselunga. Apri l&apos;icona
                    dell&apos;estensione per il progresso. Il pagamento resta a te.
                  </p>
                )}
                {extState["esselunga-ranked"] === "noext" && (
                  <p className="px-3 py-2 text-[12px] text-amber-700 bg-amber-50">
                    Estensione non rilevata: installa l&apos;estensione SpesaSmart per il riempimento automatico.
                  </p>
                )}
              </div>
            )}

            <div className="grid gap-2 md:grid-cols-2">
              <p className="flex items-start gap-1.5 text-[11px] text-stone-400">
                <ShieldCheck size={13} className="shrink-0 mt-0.5 text-primary" />
                L'agente puo preparare e guidare l'inserimento nel carrello sul sito ufficiale. L'ultimo invio ordine e il pagamento restano sempre confermati da te.
              </p>
              <p className="flex items-start gap-1.5 text-[11px] text-stone-400">
                <Clock size={13} className="shrink-0 mt-0.5 text-primary" />
                Prezzi, disponibilita, slot e minimi sono da confermare sul sito della catena al momento del checkout.
              </p>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

