-- Solo inventario: nessun indice viene modificato o eliminato.
-- Eseguire nella stessa sessione psql prima di indice_prezzi_intervento.sql.
CREATE OR REPLACE TEMP VIEW inventario_indici_prezzi AS
SELECT c.oid, c.relname AS nome, c.relkind,
       pg_get_indexdef(c.oid) AS definizione,
       pg_get_expr(i.indpred, i.indrelid) AS predicato,
       i.indisvalid, i.indisready, i.indislive,
       i.indisclustered, i.indisreplident,
       jsonb_build_object(
           'tabella', i.indrelid, 'metodo', c.relam,
           'chiavi', i.indkey::text, 'classi', i.indclass::text,
           'collazioni', i.indcollation::text, 'opzioni', i.indoption::text,
           'attributi', i.indnatts, 'chiavi_numero', i.indnkeyatts,
           'unico', i.indisunique, 'primario', i.indisprimary,
           'esclusione', i.indisexclusion,
           'espressioni', pg_get_expr(i.indexprs, i.indrelid),
           'predicato', pg_get_expr(i.indpred, i.indrelid),
           'parametri', c.reloptions, 'tablespace', c.reltablespace
       ) AS firma,
       (i.indrelid = to_regclass('public.prices') AND am.amname = 'btree'
        AND c.relkind = 'i' AND NOT i.indisunique AND NOT i.indisprimary
        AND NOT i.indisexclusion AND i.indnatts = 2 AND i.indnkeyatts = 2
        AND pg_get_indexdef(c.oid, 1, FALSE) = 'product_id'
        AND pg_get_indexdef(c.oid, 2, FALSE) = 'store_id'
        AND pg_get_expr(i.indpred, i.indrelid) = '(is_current = true)'
       ) AS atteso,
       ARRAY(SELECT pg_describe_object(d.classid, d.objid, d.objsubid)
             FROM pg_depend d
             WHERE d.refclassid = 'pg_class'::regclass AND d.refobjid = c.oid
             ORDER BY 1) AS dipendenti,
       ARRAY(SELECT conname FROM pg_constraint WHERE conindid = c.oid
             ORDER BY conname) AS vincoli,
       EXISTS(SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
              AND d.objid = c.oid AND d.deptype = 'e') AS membro_estensione
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_index i ON i.indexrelid = c.oid
JOIN pg_am am ON am.oid = c.relam
WHERE n.nspname = 'public'
  AND c.relname IN ('idx_prices_product_store', 'idx_prices_current_product_store');

SELECT current_database() AS database, current_setting('server_version') AS versione;
SELECT * FROM inventario_indici_prezzi ORDER BY nome;

-- Un nome presente ma non appartenente a un indice va comunque segnalato.
SELECT c.relname, c.relkind FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relname IN ('idx_prices_product_store', 'idx_prices_current_product_store');

SELECT CASE
    WHEN to_regclass('public.idx_prices_product_store') IS NULL
     AND to_regclass('public.idx_prices_current_product_store') IS NULL
        THEN 'Nessuno: verificare lo schema prima di creare il canonico'
    WHEN to_regclass('public.idx_prices_product_store') IS NULL
        THEN 'Solo canonico: verificare definizione e validita, nessuna rimozione'
    WHEN to_regclass('public.idx_prices_current_product_store') IS NULL
        THEN 'Solo vecchio: verificare e rinominare manualmente, senza ricostruire'
    WHEN (SELECT count(*) = 2 AND bool_and(atteso AND indisvalid AND indisready AND indislive)
          AND count(DISTINCT firma) = 1 FROM inventario_indici_prezzi)
        THEN 'Entrambi equivalenti: verificare dipendenze e procedere solo con intervento separato'
    ELSE 'Definizioni diverse o indice non valido: fermarsi e investigare'
END AS indicazione;
