# Verifiche locali parte C

Eseguire dalla cartella frontend con le dipendenze già installate. Nessun pacchetto nuovo richiesto.

```powershell
node --require ./components/scanner/__tests__/offline-build.cjs --test components/scanner/__tests__/scanner.test.cjs
npx --no-install tsc --noEmit --incremental false

$env:NODE_OPTIONS = '--require=./components/scanner/__tests__/offline-build.cjs'
$env:NEXT_FONT_GOOGLE_MOCKED_RESPONSES = (Resolve-Path 'components/scanner/__tests__/font-mock.cjs').Path
$env:NEXT_TELEMETRY_DISABLED = '1'
$env:NEXT_PUBLIC_API_URL = 'http://127.0.0.1:9/api/v1'
$env:NEXT_PUBLIC_SITE_URL = 'http://127.0.0.1:9'
npm run build
```

Usare una shell dedicata e chiuderla dopo la verifica, così le variabili restano confinate. La build prodotta usa indirizzi fittizi e un font simulato: serve solo per verifica locale.

Il preload esclude i file di ambiente e le credenziali locali prima della lettura e blocca connessioni esterne, anche nei worker. Il font remoto è simulato tramite il meccanismo di test già presente in Next.

I test usano node:test, TypeScript già installato per eseguire i moduli sorgente, un harness dei soli hook per handler/cleanup, API e browser fittizi. Il decoder ZXing esegue il WASM reale locale su immagini sintetiche EAN-13/EAN-8/UPC-A con checksum noto e su un codice errato. Nessuna immagine privata o chiamata di catalogo.

Restano manuali: verifica con camera reale su Android e iPhone scelti, permesso negato e ripristinato, arresto con cambio scheda/navigazione/background, lettura al variare di luce e orientamento e ripiego manuale. La prova OCR attende il corpus descritto in ocr-proto/README.md.
