# Prova OCR locale da preparare

Il prototipo non è implementato: mancano i circa 20 scontrini reali. Nessuna libreria OCR o chiamata cloud viene aggiunta con questa consegna. Il parser cloud resta soggetto ai blocchi del backend.

## Corpus e verità di riferimento

- Scegliere circa 20 documenti rappresentativi dei negozi e dei telefoni usati da Andrea: Android e iPhone, stampe nitide e sbiadite, foto inclinate, scontrini lunghi, quantità multiple, prodotti a peso e sconti.
- Conservare gli originali in una cartella privata fuori dal repository e dai fixture pubblici. Oscurare dati personali, carte, tessere, identificativi e codici sensibili anche nelle copie di prova; assegnare ID anonimi R01–R20. Nessun upload in produzione.
- Trascrivere e verificare manualmente negozio, data, righe, quantità, prezzo unitario, importo di riga, sconti, eventuali arrotondamenti e totale stampato. Distinguere importi di riga già netti e sconti separati per evitare doppie sottrazioni.
- Accettare JPEG, PNG, WebP e PDF come nell'app. HEIC/HEIF va convertito prima della prova con un processo separato verificato; non misurare una conversione implicita non collaudata.

## Esecuzione futura

1. Preparare una prova locale web con OCR e parser separati, senza storico, salvataggi automatici, servizi cloud o connessioni a database. Per PDF registrare anche la conversione in immagini.
2. Eseguire ciascun documento su Android e iPhone scelti, annotando modello, sistema, browser e versione del motore; misurare prima apertura, esecuzioni successive, tempo di lettura, errori e correzioni manuali necessarie.
3. Salvare risultati e trascrizioni in un'area privata per documento: ID, piattaforma, durata, righe attese/lette/corrette, totale stampato, totale riconosciuto, totale ricostruito, scarto in centesimi e motivo dell'eventuale fallimento. Riportare ogni documento, inclusi i falliti.
4. Se il web fallisce sui telefoni scelti, provare lo stesso corpus con ML Kit Android e confrontare gli stessi indicatori. Concordare prima della prova le soglie di qualità e latenza accettabili: il piano non ne fornisce di numeriche.

## Riconciliazione del totale

Usare centesimi interi o decimali esatti. Sommare gli importi di riga netti, sottrarre solo gli sconti separati e aggiungere eventuali oneri/arrotondamenti esplicitamente stampati. Per quantità o peso usare la regola di arrotondamento documentata sullo scontrino; non inferire righe mancanti dal totale e non sommare contante, carta, resto o subtotali come articoli.

Un documento è riconciliato solo se il totale riconosciuto coincide con quello trascritto e la somma ricostruita coincide con il totale stampato al centesimo. Ogni scarto residuo, anche di un centesimo, resta segnalato per revisione; non correggere automaticamente il totale per farlo tornare. Quantificare separatamente riconciliazione automatica e riconciliazione dopo correzione manuale.

## Uscita attesa

Un rapporto con tabella R01–R20, risultati su entrambi i telefoni, percentuale di documenti riconciliati, errori per tipologia di riga e tempi mediani/massimi. La scelta web o ML Kit viene motivata dai dati prima dell'editor completo. Senza corpus e dispositivi questa accettazione resta aperta.
