/**
 * Posizione di riferimento condivisa quando l'utente non ha attivato il GPS.
 *
 * DEVE essere la stessa per la RICERCA prodotti e per il CALCOLO del piano:
 * se la ricerca fosse nazionale e il piano locale, l'autocomplete proporrebbe
 * prodotti che il piano poi dichiara "non trovati" (succedeva davvero).
 */
export const DEFAULT_LOCATION = { lat: 45.4642, lng: 9.19, label: "Milano" };

/**
 * Chiede la posizione al browser e la restituisce nel formato dello store.
 * Rigetta con un messaggio GIA' pronto da mostrare all'utente: i chiamanti
 * (assistente, pagina spese) non devono reinterpretare i codici di errore.
 */
export function requestBrowserLocation(
  timeoutMs = 10000
): Promise<{ lat: number; lng: number; label: string }> {
  return new Promise((resolve, reject) => {
    if (typeof navigator === "undefined" || !navigator.geolocation) {
      reject(new Error("Questo browser non supporta la posizione: scegli una citta' dalla barra posizione."));
      return;
    }
    navigator.geolocation.getCurrentPosition(
      (pos) =>
        resolve({
          lat: pos.coords.latitude,
          lng: pos.coords.longitude,
          label: "Posizione attuale",
        }),
      () =>
        reject(
          new Error("Posizione non disponibile: puoi scegliere una citta' dalla barra posizione.")
        ),
      { timeout: timeoutMs, maximumAge: 60000 }
    );
  });
}

/**
 * Indirizzo, CAP o citta' -> coordinate, con OpenStreetMap (Nominatim, gratuito).
 * Serve dove il browser nega la posizione (browser integrati, posizione di
 * Windows spenta). Regole d'uso di Nominatim: una richiesta solo quando
 * l'utente conferma, mai durante la digitazione, e attribuzione visibile.
 * Il testo scritto dall'utente va a OpenStreetMap: lo dice la barra posizione.
 */
export async function geocodeAddress(
  query: string
): Promise<{ lat: number; lng: number; label: string }> {
  const q = query.trim();
  if (q.length < 3) throw new Error("Scrivi almeno un CAP, una via o una citta'.");
  const url =
    "https://nominatim.openstreetmap.org/search?format=jsonv2&limit=1&addressdetails=1&countrycodes=it&accept-language=it&q=" +
    encodeURIComponent(q);
  const nonDisponibile = "Ricerca indirizzo non disponibile ora: riprova tra poco o scegli una citta'.";
  let res: Response;
  try {
    res = await fetch(url, { headers: { Accept: "application/json" } });
  } catch {
    throw new Error("Ricerca indirizzo non raggiungibile: controlla la connessione o scegli una citta'.");
  }
  if (!res.ok) throw new Error(nonDisponibile);
  let found: unknown;
  try {
    found = await res.json();
  } catch {
    throw new Error(nonDisponibile); // es. pagina HTML di un portale wifi
  }
  if (!Array.isArray(found)) throw new Error(nonDisponibile);
  if (!found.length) throw new Error(`Non trovo "${q}" in Italia: prova con CAP e citta', es. "20121 Milano".`);
  const hit = found[0] as {
    lat: string; lon: string; display_name?: string;
    address?: Record<string, string | undefined>;
  };
  const lat = Number(hit.lat);
  const lng = Number(hit.lon);
  // Una posizione NaN finirebbe salvata e romperebbe mappa e ricerche.
  if (!Number.isFinite(lat) || !Number.isFinite(lng) || Math.abs(lat) > 90 || Math.abs(lng) > 180) {
    throw new Error(nonDisponibile);
  }
  return { lat, lng, label: etichetta(hit.address, hit.display_name, q) };
}

/** "Via Torino 10, Milano": via e civico piu' la citta', che da sola disambigua. */
function etichetta(a: Record<string, string | undefined> | undefined, display?: string, q?: string) {
  const via = [a?.road ?? a?.pedestrian ?? a?.square, a?.house_number].filter(Boolean).join(" ");
  const citta = a?.city ?? a?.town ?? a?.village ?? a?.municipality ?? a?.postcode;
  const label = [via, citta].filter(Boolean).join(", ");
  return label || display?.split(",").slice(0, 3).map((s) => s.trim()).join(", ") || q || "Indirizzo";
}
