"use client";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronUp, Store as StoreIcon } from "lucide-react";
import { getNearbySummary, NearbyChain } from "@/lib/api";

// Supermercati in zona per la posizione e il raggio scelti: risponde a "chi c'e'
// vicino a me?" prima di cercare. Dice anche che prezzo l'app conosce per ogni
// catena, perche' "Conad a 300 m" non significa "prezzo di quello scaffale".

const PREZZI: Record<NonNullable<NearbyChain["prezzi"]>, { label: string; tone: string }> = {
  negozio: { label: "prezzi del negozio", tone: "text-green-800 bg-green-50 border-green-200" },
  online: { label: "prezzi spesa online", tone: "text-sky-800 bg-sky-50 border-sky-200" },
  offerte: { label: "solo offerte", tone: "text-amber-800 bg-amber-50 border-amber-200" },
};

function distanza(km: number) {
  return km < 1 ? `${Math.round(km * 1000)} m` : `${km.toFixed(1).replace(".", ",")} km`;
}

interface Props {
  lat: number;
  lng: number;
  radiusKm: number;
  /** Con un'area disegnata il riepilogo resta sul cerchio: va detto. */
  areaAttiva?: boolean;
}

export default function NearbyStores({ lat, lng, radiusKm, areaAttiva }: Props) {
  const [aperto, setAperto] = useState(false);
  const { data, isFetching, isError } = useQuery({
    queryKey: ["nearby-summary", lat.toFixed(4), lng.toFixed(4), radiusKm],
    queryFn: () => getNearbySummary(lat, lng, radiusKm),
    staleTime: 10 * 60 * 1000,
  });

  const negozi = data?.chains.reduce((n, c) => n + c.stores, 0) ?? 0;
  const titolo = isFetching && !data
    ? "Cerco i supermercati in zona..."
    : isError
      ? "Supermercati in zona non disponibili ora"
      : negozi > 0
        ? `${negozi} supermercat${negozi === 1 ? "o" : "i"} entro ${radiusKm} km - ${data!.chains.length} insegn${data!.chains.length === 1 ? "a" : "e"}`
        : `Nessun supermercato in elenco entro ${radiusKm} km`;

  return (
    <div className="bg-white border rounded-xl shadow-sm">
      <button
        onClick={() => setAperto((a) => !a)}
        disabled={!data}
        className="w-full flex items-center gap-2 px-3 py-2 text-left"
        aria-expanded={aperto}
      >
        <StoreIcon size={16} className="text-primary shrink-0" />
        <span className="flex-1 min-w-0 text-sm font-medium text-deep">{titolo}</span>
        {data && (aperto ? <ChevronUp size={16} /> : <ChevronDown size={16} />)}
      </button>

      {aperto && data && (
        <div className="border-t px-3 py-2 flex flex-col gap-2">
          {areaAttiva && (
            <p className="text-[11px] text-stone-500">
              Conto i negozi nel cerchio di {radiusKm} km, non nell'area disegnata.
            </p>
          )}
          {data.chains.map((c) => (
            <div key={c.slug} className="flex items-start gap-2 min-w-0">
              <div className="flex-1 min-w-0">
                <p className="text-sm text-stone-800">
                  <span className="font-semibold">{c.name}</span>{" "}
                  <span className="text-stone-500">
                    - {c.stores} negoz{c.stores === 1 ? "io" : "i"}, il piu' vicino a {distanza(c.nearest_km)}
                  </span>
                </p>
                {(c.nearest_name || c.nearest_address) && (
                  <p className="text-[11px] text-stone-400 truncate">
                    {[c.nearest_name, c.nearest_address].filter(Boolean).join(" - ")}
                  </p>
                )}
              </div>
              {c.prezzi && (
                <span className={`shrink-0 text-[10px] font-semibold border rounded-full px-2 py-0.5 ${PREZZI[c.prezzi].tone}`}>
                  {PREZZI[c.prezzi].label}
                </span>
              )}
            </div>
          ))}
          {data.online_only.length > 0 && (
            <p className="text-[12px] text-stone-600 border-t pt-2">
              <span className="font-semibold">Anche con la spesa online:</span>{" "}
              {data.online_only.map((c) => c.name).join(", ")}. I loro negozi fisici non sono
              ancora in elenco: la consegna o il ritiro nella tua zona va verificato sul sito della catena.
            </p>
          )}
        </div>
      )}
    </div>
  );
}
