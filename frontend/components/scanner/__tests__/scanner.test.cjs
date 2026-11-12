const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");
const frontend = path.resolve(__dirname, "../../..");

// Esegue i moduli reali con sole dipendenze browser/API sostituite.
function load(relative, mocks = {}, globals = {}) {
  const cache = new Map();
  function evaluate(file) {
    if (cache.has(file)) return cache.get(file).exports;
    const module = { exports: {} };
    cache.set(file, module);
    const code = ts.transpileModule(fs.readFileSync(file, "utf8"), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
    }).outputText;
    const localRequire = (name) => {
      if (Object.hasOwn(mocks, name)) return mocks[name];
      if (name.startsWith(".") || name.startsWith("@/")) {
        const base = name.startsWith("@/") ? path.join(frontend, name.slice(2)) : path.resolve(path.dirname(file), name);
        const target = [base + ".ts", base + ".tsx", base].find((p) => fs.existsSync(p) && fs.statSync(p).isFile());
        return evaluate(target);
      }
      return require(name);
    };
    const run = vm.runInNewContext("(function(require,module,exports){" + code + "\n})", {
      console, setTimeout, clearTimeout, ...globals,
    }, { filename: file });
    run(localRequire, module, module.exports);
    return module.exports;
  }
  return evaluate(path.join(frontend, relative));
}

function cameraRig({ permission, decode = async () => null } = {}) {
  const document = new EventTarget();
  document.hidden = false;
  document.createElement = () => ({ getContext: () => ({ drawImage() {}, getImageData: () => ({ data: new Uint8ClampedArray(4), width: 1, height: 1 }) }) });
  const window = new EventTarget();
  window.isSecureContext = true;
  const track = new EventTarget();
  track.stops = 0;
  track.stop = () => track.stops++;
  const stream = { getTracks: () => [track] };
  const video = { readyState: 2, videoWidth: 640, videoHeight: 480, srcObject: null, pauses: 0, play: async () => {}, pause() { this.pauses++; } };
  const events = { detected: [], errors: [], stops: 0 };
  const timers = new Map();
  let timerId = 0;
  let requests = 0;
  const navigator = { mediaDevices: { getUserMedia: async (constraints) => {
    requests++;
    assert.equal(constraints.audio, false);
    assert.equal(constraints.video.facingMode.ideal, "environment");
    return permission ? permission(stream) : stream;
  } } };
  const globals = { document, window, navigator, setTimeout: (fn) => { timers.set(++timerId, fn); return timerId; }, clearTimeout: (id) => timers.delete(id) };
  const { createCameraSession } = load("components/scanner/camera-session.ts", { "./decode-barcode": { decodeBarcodeFrame: decode } }, globals);
  const callbacks = { onDetected: (bc) => events.detected.push(bc), onError: (message) => events.errors.push(message), onStop: () => events.stops++ };
  const session = createCameraSession(video, callbacks, decode);
  return { session, document, window, track, stream, video, events, timers, globals, callbacks, get requests() { return requests; } };
}

for (const name of ["NotAllowedError", "NotFoundError", "NotReadableError"]) {
  test("fotocamera: ripiego manuale per " + name, async () => {
    const rig = cameraRig({ permission: async () => { throw { name }; } });
    await rig.session.start();
    assert.equal(rig.events.errors.length, 1);
    assert.match(rig.events.errors[0], /manualmente/);
    assert.equal(rig.events.stops, 1);
    assert.equal(rig.video.srcObject, null);
  });
}

test("fotocamera: una sola lettura e arresto prima della ricerca", async () => {
  let calls = 0;
  const rig = cameraRig({ decode: async () => { calls++; return "4006381333931"; } });
  await rig.session.start();
  await rig.session.start();
  assert.equal(calls, 1);
  assert.equal(rig.requests, 1);
  assert.deepEqual(rig.events.detected, ["4006381333931"]);
  assert.equal(rig.track.stops, 1);
  assert.equal(rig.video.srcObject, null);
  assert.equal(rig.timers.size, 0);
});

for (const exit of ["visibilitychange", "pagehide", "stop", "ended"]) {
  test("fotocamera: arresto su " + exit, async () => {
    const rig = cameraRig();
    await rig.session.start();
    assert.equal(rig.timers.size, 1);
    if (exit === "visibilitychange") { rig.document.hidden = true; rig.document.dispatchEvent(new Event(exit)); }
    if (exit === "pagehide") rig.window.dispatchEvent(new Event(exit));
    if (exit === "ended") rig.track.dispatchEvent(new Event(exit));
    if (exit === "stop") rig.session.stop();
    rig.session.stop();
    assert.equal(rig.track.stops, 1);
    assert.equal(rig.events.stops, 1);
    assert.equal(rig.timers.size, 0);
    assert.equal(rig.video.srcObject, null);
  });
}

test("fotocamera: permesso concesso dopo lo smontaggio", async () => {
  let allow;
  const rig = cameraRig({ permission: (stream) => new Promise((resolve) => { allow = () => resolve(stream); }) });
  const pending = rig.session.start();
  rig.session.stop();
  allow();
  await pending;
  assert.equal(rig.track.stops, 1);
  assert.equal(rig.video.srcObject, null);
  assert.equal(rig.events.detected.length, 0);
});

test("fotocamera: risultato tardivo ignorato senza frame concorrenti", async () => {
  let resolve;
  let calls = 0;
  const rig = cameraRig({ decode: () => { calls++; return new Promise((done) => { resolve = done; }); } });
  const pending = rig.session.start();
  await new Promise(setImmediate);
  assert.equal(calls, 1);
  assert.equal(rig.timers.size, 0);
  rig.session.stop();
  resolve("4006381333931");
  await pending;
  assert.equal(rig.events.detected.length, 0);
});

test("fotocamera: errore decoder arresta le tracce", async () => {
  const rig = cameraRig({ decode: async () => { throw new Error("WASM"); } });
  await rig.session.start();
  assert.equal(rig.track.stops, 1);
  assert.match(rig.events.errors[0], /manualmente/);
});

test("fotocamera: browser non sicuro non chiede il permesso", async () => {
  const rig = cameraRig();
  rig.window.isSecureContext = false;
  await rig.session.start();
  assert.equal(rig.requests, 0);
  assert.match(rig.events.errors[0], /HTTPS/);
});

const { receiptFileError, RECEIPT_ACCEPT, MAX_RECEIPT_BYTES } = load("components/scanner/receipt-file.ts");
for (const file of [
  { name: "foto.HEIC", type: "" }, { name: "foto.heif", type: "image/jpeg" },
  { name: "foto.jpg", type: "image/heic" }, { name: "foto", type: "image/heif-sequence" },
]) {
  test("HEIC/HEIF respinto: " + file.name + " / " + file.type, () => {
    assert.match(receiptFileError({ ...file, size: 100 }), /HEIC.*HEIF.*converti/);
  });
}

test("formati allineati al backend e limite 10 MB", () => {
  assert.equal(RECEIPT_ACCEPT, "image/jpeg,image/png,image/webp,application/pdf");
  for (const type of RECEIPT_ACCEPT.split(",")) {
    assert.equal(receiptFileError({ name: "scontrino", type, size: MAX_RECEIPT_BYTES }), null);
  }
  assert.match(receiptFileError({ name: "x.jpg", type: "image/gif", size: 100 }), /Formato/);
  assert.match(receiptFileError({ name: "x.jpg", type: "", size: 100 }), /Formato/);
  assert.match(receiptFileError({ name: "x.jpg", type: "image/jpeg", size: MAX_RECEIPT_BYTES + 1 }), /10 MB/);
  assert.match(receiptFileError({ name: "x.jpg", type: "image/jpeg", size: 0 }), /vuoto/);
});

// Immagini EAN sintetiche indipendenti dal writer ZXing, senza fixture private.
const L = ["0001101","0011001","0010011","0111101","0100011","0110001","0101111","0111011","0110111","0001011"];
const G = ["0100111","0110011","0011011","0100001","0011101","0111001","0000101","0010001","0001001","0010111"];
const parity = ["LLLLLL","LLGLGG","LLGGLG","LLGGGL","LGLLGG","LGGLLG","LGGGLL","LGLGLG","LGLGGL","LGGLGL"];
function barcodeImage(code) {
  const right = (digits) => [...digits].map((d) => [...L[+d]].map((b) => b === "0" ? "1" : "0").join("")).join("");
  const left = code.length === 8 ? [...code.slice(0,4)].map((d) => L[+d]).join("") : [...code.slice(1,7)].map((d,i) => (parity[+code[0]][i] === "L" ? L : G)[+d]).join("");
  const bits = "0".repeat(12) + "101" + left + "01010" + right(code.slice(code.length === 8 ? 4 : 7)) + "101" + "0".repeat(12);
  const width = bits.length * 3;
  const height = 160;
  const data = new Uint8ClampedArray(width * height * 4).fill(255);
  for (let y = 12; y < height - 12; y++) for (let x = 0; x < width; x++) if (bits[Math.floor(x/3)] === "1") {
    const i = (y*width+x)*4; data[i] = data[i+1] = data[i+2] = 0;
  }
  return { data, width, height };
}

test("ZXing WASM reale legge EAN-13, EAN-8, UPC-A e rifiuta checksum errato, senza rete", async () => {
  const zxing = require("zxing-wasm/reader");
  const wasmBinary = fs.readFileSync(require.resolve("zxing-wasm/reader/zxing_reader.wasm"));
  let localPath;
  const decoder = load("components/scanner/decode-barcode.ts", { "zxing-wasm/reader": {
    ...zxing,
    setZXingModuleOverrides(overrides) {
      localPath = overrides.locateFile("zxing_reader.wasm", "https://cdn.invalid/");
      zxing.setZXingModuleOverrides({ ...overrides, wasmBinary });
    },
  } });
  assert.deepEqual(Array.from(decoder.BARCODE_OPTIONS.formats), ["EAN-13", "EAN-8", "UPC-A"]);
  assert.equal(await decoder.decodeBarcodeFrame(barcodeImage("4006381333931")), "4006381333931");
  assert.equal(await decoder.decodeBarcodeFrame(barcodeImage("96385074")), "96385074");
  assert.equal(await decoder.decodeBarcodeFrame(barcodeImage("0036000291452")), "036000291452");
  assert.equal(await decoder.decodeBarcodeFrame(barcodeImage("4006381333932")), null);
  assert.equal(localPath, "/scanner/zxing.wasm");
});

// Harness dei soli hook: esegue JSX, handler ed effetti reali senza aggiungere dipendenze DOM.
function hooks() {
  const slots = [];
  const effects = [];
  let cursor = 0;
  const react = {
    useState(initial) { const i = cursor++; slots[i] ??= { value: typeof initial === "function" ? initial() : initial }; return [slots[i].value, (value) => { slots[i].value = typeof value === "function" ? value(slots[i].value) : value; }]; },
    useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial }; },
    useMemo(fn) { cursor++; return fn(); },
    useEffect(fn, deps) { const i = cursor++; const old = slots[i]; if (!old || !deps || deps.some((v,j) => v !== old.deps[j])) { slots[i] = { deps, cleanup: old?.cleanup }; effects.push(() => { slots[i].cleanup?.(); slots[i].cleanup = fn(); }); } },
  };
  const jsx = (type, props) => ({ type, props });
  return { reset() { slots.length = 0; effects.length = 0; cursor = 0; }, mocks: { react, "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" } }, render(fn, props = {}) { cursor = 0; return fn(props); }, commit() { effects.splice(0).forEach((fn) => fn()); }, unmount() { slots.forEach((slot) => slot?.cleanup?.()); } };
}
function find(tree, predicate) {
  if (!tree) return;
  if (Array.isArray(tree)) { for (const item of tree) { const found = find(item, predicate); if (found) return found; } return; }
  if (typeof tree !== "object") return;
  if (predicate(tree)) return tree;
  return find(tree.props?.children, predicate);
}
const textContent = (tree) => JSON.stringify(tree);
const noop = () => null;
function pageMocks(harness, api) {
  return { ...harness.mocks, "@/lib/api": api,
    "@/lib/store": { useAppStore: () => ({ location: { lat: 45, lng: 9 }, radiusKm: 5 }) },
    "@/lib/email": { isValidEmail: () => false, readStoredEmail: () => "", storeEmail() {} },
    "@/lib/location": { DEFAULT_LOCATION: { lat: 45, lng: 9 } },
    "next/link": { __esModule: true, default: noop }, "lucide-react": new Proxy({}, { get: () => noop }),
    ...Object.fromEntries(["PriceCard", "AvvisoConfrontoMisto", "LocationBar", "ProductPicker", "RebuildResult"].map((name) => ["@/components/ui/"+name, { __esModule: true, default: noop }])),
    "@/components/scanner/BarcodeCamera": { __esModule: true, default: function BarcodeCamera() {} },
  };
}

test("scanner: input manuale e lettura camera chiamano scanBarcode senza ricerche duplicate", async () => {
  const harness = hooks();
  const calls = [];
  let finish;
  const page = load("app/scanner/page.tsx", pageMocks(harness, { scanBarcode: (...args) => { calls.push(args); return new Promise((resolve) => { finish = resolve; }); } }));
  const parent = harness.render(page.default);
  const tab = find(parent, (n) => n.type?.name === "BarcodeTab");
  harness.reset();
  const render = () => harness.render(tab.type, tab.props);
  let tree = render();
  find(tree, (n) => n.type === "input").props.onChange({ target: { value: " 4006381333931 " } });
  tree = render();
  const enter = find(tree, (n) => n.type === "input").props.onKeyDown;
  const pending = enter({ key: "Enter" });
  enter({ key: "Enter" });
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0], ["4006381333931",45,9,5]);
  finish({ product: null, prices: [], message: "Prodotto sconosciuto" });
  await pending;
  tree = render();
  assert.match(textContent(tree), /Prodotto sconosciuto/);
  find(tree, (n) => n.type?.name === "BarcodeCamera").props.onDetected("96385074");
  assert.equal(calls.length, 2);
  assert.equal(calls[1][0], "96385074");
  finish({ product: null, prices: [] });
  await new Promise(setImmediate);
});

test("HEIC respinto nella pagina spese prima di parseReceiptFor e prima del controllo email", async () => {
  const harness = hooks();
  let uploads = 0;
  const page = load("app/spese/page.tsx", pageMocks(harness, { parseReceiptFor: () => { uploads++; } }));
  let tree = harness.render(page.default);
  const input = find(tree, (n) => n.props?.id === "spese-file");
  assert.equal(input.props.accept, RECEIPT_ACCEPT);
  input.props.onChange({ target: { files: [{ name: "foto.HEIC", type: "image/heic", size: 100 }] } });
  await new Promise(setImmediate);
  tree = harness.render(page.default);
  assert.equal(uploads, 0);
  assert.match(textContent(tree), /HEIC.*HEIF non supportato/);
});

test("HEIC respinto anche nella scheda scontrino scanner prima di parseReceipt", async () => {
  const harness = hooks();
  let uploads = 0;
  const page = load("app/scanner/page.tsx", pageMocks(harness, { parseReceipt: () => { uploads++; } }));
  let parent = harness.render(page.default);
  find(parent, (n) => n.type === "button" && textContent(n).includes("Scontrino")).props.onClick();
  parent = harness.render(page.default);
  const tab = find(parent, (n) => n.type?.name === "ScontrinoTab");
  harness.reset();
  let tree = harness.render(tab.type);
  const input = find(tree, (n) => n.type === "input");
  assert.equal(input.props.accept, RECEIPT_ACCEPT);
  await input.props.onChange({ target: { files: [{ name: "foto.heif", type: "image/heif", size: 100 }] } });
  tree = harness.render(tab.type);
  assert.equal(uploads, 0);
  assert.match(textContent(tree), /HEIC.*HEIF non supportato/);
});

test("componente camera: lo smontaggio chiude la sessione reale", async () => {
  const rig = cameraRig();
  const harness = hooks();
  const component = load("components/scanner/BarcodeCamera.tsx", {
    ...harness.mocks, "./decode-barcode": { decodeBarcodeFrame: async () => null },
  }, rig.globals).default;
  let tree = harness.render(component, { onDetected() {} });
  harness.commit();
  find(tree, (n) => n.type === "button").props.onClick();
  tree = harness.render(component, { onDetected() {} });
  find(tree, (n) => n.type === "video").props.ref.current = rig.video;
  harness.commit();
  await new Promise(setImmediate);
  assert.equal(rig.video.srcObject, rig.stream);
  harness.unmount();
  assert.equal(rig.video.srcObject, null);
  assert.equal(rig.track.stops, 1);
});


test("asset WASM locale: contenuto installato, MIME corretto e generazione statica", async () => {
  const route = load("app/scanner/zxing.wasm/route.ts", {}, { process: { cwd: () => frontend }, Response });
  assert.equal(route.dynamic, "force-static");
  const response = await route.GET();
  assert.equal(response.headers.get("content-type"), "application/wasm");
  assert.deepEqual(Buffer.from(await response.arrayBuffer()), fs.readFileSync(require.resolve("zxing-wasm/reader/zxing_reader.wasm")));
});

test("scanner: errore API leggibile e input manuale ancora disponibile", async () => {
  const harness = hooks();
  let requests = 0;
  const page = load("app/scanner/page.tsx", pageMocks(harness, { scanBarcode: async () => { requests++; throw new Error("Dettaglio riservato"); } }));
  const tab = find(harness.render(page.default), (n) => n.type?.name === "BarcodeTab");
  harness.reset();
  const render = () => harness.render(tab.type, tab.props);
  let tree = render();
  find(tree, (n) => n.type === "input").props.onChange({ target: { value: "96385074" } });
  tree = render();
  await find(tree, (n) => n.type === "button" && n.props.children === "Cerca").props.onClick();
  tree = render();
  assert.equal(requests, 1);
  assert.match(textContent(tree), /Ricerca non riuscita/);
  assert.doesNotMatch(textContent(tree), /Dettaglio riservato/);
  assert.equal(find(tree, (n) => n.type === "input").props.value, "96385074");
});
