# Indice prezzi correnti: procedura del proprietario

Questa procedura e i due script SQL sono preparati, non eseguiti. Non sono
richiamati dal runner o dai workflow. Non modificare gli altri indici.
Il nome canonico e `public.idx_prices_current_product_store`, B-tree su
`prices(product_id, store_id) WHERE is_current = TRUE`.

Prima distribuire lo schema/runner aggiornati, poi sospendere i workflow
scrittori e attendere che finiscano tutti i run attivi. Mantenere esclusione
DDL per tutta la sessione: fra controllo e DROP concorrente non esiste una
transazione unica. Annotare database, versione Postgres, definizioni,
predicati, validita/ready/live, vincoli e dipendenze restituiti dall'inventario.
Verificare anche eventuali script esterni che usano i nomi degli indici.
Non usare credenziali nei file o negli argomenti della shell: configurare
la connessione psql separatamente con i normali strumenti del proprietario.

Avviare `psql -X` sul database scelto e caricare soltanto l'inventario:

```sql
\i infra/indice_prezzi_inventario.sql
```

La vista temporanea legge il catalogo nella sessione corrente, non una copia.
La firma confronta tabella, metodo, chiavi/inclusioni, classi operatore,
collazioni, ordinamento, espressioni, predicato, unicita, parametri e tablespace.
Il controllo e conservativo: varianti logicamente equivalenti ma scritte in
modo diverso richiedono revisione manuale.

| Inventario | Azione |
| --- | --- |
| Entrambi presenti, attesi, validi e firme identiche | Dopo verifica delle dipendenze caricare lo script separato sotto. |
| Solo vecchio, atteso e valido | Nessuna scansione/ricostruzione: dopo revisione eseguire `ALTER INDEX public.idx_prices_product_store RENAME TO idx_prices_current_product_store;`, poi ripetere inventario. |
| Solo canonico, atteso e valido | Nessuna modifica. |
| Definizioni diverse, oggetti non indice, invalidi o dipendenze | Fermarsi: non eliminare e non rinominare automaticamente. |
| Nessuno | Indagare prima di creare un indice; non rientra nella rimozione del doppione. |

Solo nel primo caso e nella stessa sessione:

```sql
\i infra/indice_prezzi_intervento.sql
```

Lo script ricontrolla il catalogo e rifiuta dipendenze/vincoli, replica identity,
CLUSTER e appartenenza a estensioni. Usa soltanto `DROP INDEX CONCURRENTLY`
sul vecchio nome, senza CASCADE. Non eseguirlo dentro BEGIN o con `psql -1`.
Non applica automaticamente il caso solo vecchio. Il proprietario deve riesaminare
qualsiasi errore/interruzione del DROP e ripetere l'inventario prima di ritentare.

Dopo: rieseguire l'inventario, verificare il canonico valido, riavviare
`ensure_schema` in un ambiente di prova e controllare che non ricrei il vecchio.
Riabilitare poi i workflow. In un eventuale rollback del codice mantenere il
nome canonico; non ricreare il doppione come rollback automatico.

Verifica locale usa e getta prevista: entrambi equivalenti, solo vecchio,
solo canonico, definizioni diverse; ripetere `ensure_schema` due volte e
verificare gli indici risultanti. I test Python con connessione fittizia
coprono il riavvio e le definizioni emesse, ma non sostituiscono un collaudo
DDL su Postgres. Occorrono anche un caso invalido e un caso con dipendenze.

Riferimenti: [DROP INDEX](https://www.postgresql.org/docs/current/sql-dropindex.html),
[catalogo pg_index](https://www.postgresql.org/docs/current/catalog-pg-index.html).
Il collegamento da DEPLOY.md va aggiunto dal responsabile di quel file.
