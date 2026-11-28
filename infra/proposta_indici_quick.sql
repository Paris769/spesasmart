-- Proposta di indici per POST /lists/optimize-quick — PREPARATA, NON ESEGUITA.
--
-- Scritta il 2026-11-28 dal cantiere "Prezzi rapidi". Nessuno di questi
-- comandi e' stato lanciato, e nessun runner o workflow li richiama: decide il
-- titolare se e quando. Vanno eseguiti uno alla volta, fuori da BEGIN (cosi'
-- vuole CREATE INDEX CONCURRENTLY), con gli scrittori (scraper) fermi o in un
-- momento tranquillo, come per infra/indici_prezzi.md.
--
-- NON SERVONO per rispettare i traguardi. Con le sole modifiche alle query
-- (backend/app/api/v1/endpoints/lists.py) una lista di 10 voci a Pantigliate
-- (MI), raggio 10 km, e' passata da 24-40 secondi a circa 2 (4,5 quando le
-- connessioni sono da riaprire) e a 0,03 secondi quando le voci sono gia' in
-- memoria. Questi indici toglierebbero una parte di quello che resta.
--
-- I benefici qui sotto sono STIME ragionate sui piani (EXPLAIN senza ANALYZE)
-- e sui tempi misurati dall'endpoint: non sono misure, perche' per misurarli
-- bisognerebbe creare gli indici. Dopo averli creati va rifatto l'EXPLAIN
-- della query (vedi "Verifica" in fondo) e, se il piano non cambia, l'indice
-- va tolto: un indice non usato costa e basta.


-- ─────────────────────────────────────────────────────────────────────────
-- 1. Prefiltro dei candidati: trigrammi su nome + marca
-- ─────────────────────────────────────────────────────────────────────────
-- Cosa fa oggi la query: per ogni voce legge TUTTI i prodotti (~87 mila righe,
-- 23 MB) e tiene quelli che contengono la parola cercata nel nome o nella
-- marca; solo su quelli calcola espressioni regolari e full-text. E' gia'
-- molto piu' leggero di prima (una voce e' scesa da ~2,4 a 0,2-0,5 secondi,
-- misurati), ma resta una scansione completa per voce: la stima e' che valga
-- 0,1-0,2 secondi di CPU del database, piu' o meno meta' di quello che resta.
--
-- Con questo indice Postgres va direttamente alle righe che contengono la
-- parola (Bitmap Index Scan, pochi millisecondi). Stima: la lista di 10 voci
-- non ancora in memoria scende da ~2 secondi a ~1-1,3, e il database lavora
-- meno quando arrivano piu' liste insieme.
--
-- Costo: circa 25 MB su disco (l'indice gemello sul solo nome,
-- idx_products_name_trgm, ne occupa 18). La creazione legge la tabella due
-- volte (23 MB) e scrive l'indice: pochi secondi, peso minimo sul budget di IO.
-- Poi ogni prodotto inserito, o rinominato, aggiorna anche questo indice: con
-- gli scraper che scrivono una volta al giorno e' trascurabile. Gli UPDATE
-- che non toccano nome e marca non lo aggiornano.
--
-- Vincolo: l'espressione deve restare IDENTICA a _PREFILTER_SQL in lists.py,
-- altrimenti Postgres non riconosce l'indice e lo ignora in silenzio. Se un
-- giorno cambia l'una va ricreato l'altro.
--
-- Aggiornamento (stesso giorno): optimize-quick ora screma i candidati su
-- una copia in memoria del catalogo (lists._indice_prodotti) e legge solo
-- quegli id per chiave primaria; la scansione completa resta solo quando la
-- copia non e' pronta (primi secondi dopo un riavvio) o la parola e' troppo
-- comune (> 8.000 prodotti). Questo indice servirebbe quindi soprattutto in
-- quei casi, e alla rilettura della copia non serve (legge tutto comunque).
--
-- Limite: non aiuta le voci la cui parola piu' lunga ha meno di 3 lettere
-- (es. "te'"): un indice a trigrammi non puo' cercarle, e la query continua a
-- funzionare come oggi.

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_products_quick_prefilter
    ON public.products
    USING gin (
        (lower(translate(name || ' ' || COALESCE(brand, ''), chr(304) || chr(8490), 'ik') COLLATE "C"))
        gin_trgm_ops
    );


-- ─────────────────────────────────────────────────────────────────────────
-- 2. Negozi entro il raggio: indice spaziale sulla forma usata dalle query
-- ─────────────────────────────────────────────────────────────────────────
-- Tutte le query "negozi vicini" del backend (optimize-quick, ma anche
-- /stores/nearby-summary, /offers/nearby, la ricerca prodotti, lo scanner)
-- scrivono ST_DWithin(s.coordinates::geography, punto, raggio). L'indice che
-- esiste, idx_stores_coordinates, e' sulla colonna geometry: con il cast a
-- geography non e' utilizzabile, e ogni query calcola la distanza per tutti
-- i ~7.800 negozi. In optimize-quick succede una volta per voce.
--
-- Beneficio stimato: qualche decina di millisecondi di CPU in meno per query
-- (piccolo per optimize-quick, ma vale per ogni endpoint che filtra per
-- distanza). In optimize-quick la condizione e' in OR con i negozi online:
-- Postgres puo' combinare questo indice con idx_stores_online, ma non e'
-- garantito che lo faccia. Va verificato con l'EXPLAIN.
--
-- Costo: la tabella ha 7.800 righe (1,9 MB). L'indice occupa meno di 1 MB e
-- si crea in meno di un secondo. I negozi cambiano di rado.

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_stores_coordinates_geog
    ON public.stores
    USING gist ((coordinates::geography));


-- ─────────────────────────────────────────────────────────────────────────
-- Nota: indice dei prezzi correnti
-- ─────────────────────────────────────────────────────────────────────────
-- Nessun indice nuovo sui prezzi. La query usa l'indice parziale che c'e'
-- gia', prices(product_id, store_id) WHERE is_current, ora con tutte e due le
-- colonne (prima solo product_id: leggeva i prezzi di tutti i negozi
-- d'Italia e poi scartava quelli fuori zona). Oggi ne esistono due copie
-- identiche, idx_prices_product_store e idx_prices_current_product_store
-- (260 MB l'una): il planner ha scelto la prima, ma vanno bene entrambe.
-- Togliere il doppione resta la procedura di infra/indici_prezzi.md e non
-- cambia nulla per questo endpoint.


-- ─────────────────────────────────────────────────────────────────────────
-- Verifica dopo la creazione (sola lettura)
-- ─────────────────────────────────────────────────────────────────────────
-- 1) Gli indici ci sono e sono validi:
--      SELECT indexrelid::regclass, indisvalid, indisready
--      FROM pg_index
--      WHERE indexrelid::regclass::text IN
--            ('idx_products_quick_prefilter', 'idx_stores_coordinates_geog');
--    Un indice rimasto "invalid" dopo un CONCURRENTLY interrotto va tolto
--    con DROP INDEX CONCURRENTLY e ricreato.
--
-- 2) La query li usa. EXPLAIN (senza ANALYZE) della query di una voce, per
--    esempio:
--      EXPLAIN SELECT pp.id FROM products pp
--      WHERE lower(translate(pp.name || ' ' || COALESCE(pp.brand, ''),
--                            chr(304) || chr(8490), 'ik') COLLATE "C") LIKE '%latte%';
--    Atteso: "Bitmap Index Scan on idx_products_quick_prefilter" al posto di
--    "Seq Scan on products".
--      EXPLAIN SELECT s.id FROM stores s
--      WHERE ST_DWithin(s.coordinates::geography,
--                       ST_Point(9.3536, 45.4069)::geography, 10000);
--    Atteso: "Index Scan using idx_stores_coordinates_geog".
--
-- 3) Tempi: stessa lista prima e dopo, su una voce non in memoria
--    (il campo "timing_ms" della risposta di optimize-quick).
--
-- Per tornare indietro:
--      DROP INDEX CONCURRENTLY IF EXISTS public.idx_products_quick_prefilter;
--      DROP INDEX CONCURRENTLY IF EXISTS public.idx_stores_coordinates_geog;
