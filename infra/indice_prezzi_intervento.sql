-- SOLO PER IL PROPRIETARIO, dopo inventario e revisione; mai avvio automatico.
-- Usare psql -X, senza -1/--single-transaction, nella stessa sessione
-- dell'inventario. La vista temporanea deve esistere e i writer essere fermi.
\set ON_ERROR_STOP on
SELECT COALESCE(
    (SELECT count(*) = 2
        AND bool_and(atteso AND indisvalid AND indisready AND indislive)
        AND count(DISTINCT firma) = 1
        AND bool_and(cardinality(dipendenti) = 0 AND cardinality(vincoli) = 0
                     AND NOT membro_estensione AND NOT indisclustered AND NOT indisreplident)
     FROM inventario_indici_prezzi), FALSE) AS rimozione_verificata
\gset
\if :rimozione_verificata
    DROP INDEX CONCURRENTLY public.idx_prices_product_store;
\else
    -- \quit non accetta un codice d'uscita: l'errore, con ON_ERROR_STOP,
    -- fa uscire psql con stato diverso da zero.
    DO $$ BEGIN RAISE EXCEPTION 'STOP: rimozione non verificata; nessuna modifica eseguita.'; END $$;
\endif
-- Verifica successiva: deve restare solo il canonico valido.
SELECT * FROM inventario_indici_prezzi ORDER BY nome;
