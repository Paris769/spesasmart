import { readFile } from "node:fs/promises";
import { join } from "node:path";

export const runtime = "nodejs";
export const dynamic = "force-static";

export async function GET() {
  // Next genera l'asset durante la build dalla versione già installata.
  const wasm = await readFile(join(process.cwd(), "node_modules/zxing-wasm/dist/reader/zxing_reader.wasm"));
  return new Response(wasm, { headers: { "Content-Type": "application/wasm" } });
}
