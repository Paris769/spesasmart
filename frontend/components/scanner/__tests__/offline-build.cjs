// Isola build e worker: nessuna lettura di credenziali o rete esterna.
const fs = require("node:fs");
const path = require("node:path");
const sensitive = (file) => typeof file === "string" && /^\.(env(?:\.|$)|db_url|render(?:\.|$))/i.test(path.basename(file));
const missing = () => Object.assign(new Error("File escluso dalla verifica locale"), { code: "ENOENT" });
for (const method of ["readFileSync", "statSync"]) {
  const original = fs[method];
  fs[method] = function(file, ...args) { if (sensitive(file)) throw missing(); return original.call(this, file, ...args); };
}
const read = fs.readFile;
fs.readFile = function(file, ...args) {
  if (sensitive(file)) return queueMicrotask(() => args.at(-1)(missing()));
  return read.call(this, file, ...args);
};
const readAsync = fs.promises.readFile;
fs.promises.readFile = async function(file, ...args) { if (sensitive(file)) throw missing(); return readAsync.call(this, file, ...args); };
const net = require("node:net");
const connect = net.Socket.prototype.connect;
net.Socket.prototype.connect = function(...args) {
  const options = net._normalizeArgs(args)[0];
  if (!options.path && !["127.0.0.1", "::1", "localhost"].includes(options.host)) {
    throw new Error("Rete esterna bloccata durante la verifica locale");
  }
  return connect.apply(this, args);
};
