// Read the existing operator selection once per SCM start in the Node worker.
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const [major, minor] = process.versions.node.split(".").map(Number);
if (major < 22 || (major === 22 && minor < 13)) {
  throw new Error("Bundled Node.js runtime is below the supported minimum 22.13");
}
const file = join(process.env.ProgramData, "Plasma", "config", "selected-ppu-alias");
let alias = "";
try {
  const raw = readFileSync(file);
  const bom = raw.subarray(0, 2).toString("hex");
  alias = (bom === "fffe" ? raw.subarray(2).toString("utf16le")
    : bom === "feff" ? raw.subarray(2).swap16().toString("utf16le")
    : raw.toString("utf8")).trim();
} catch (err) {
  if (err.code !== "ENOENT") throw err;
}
process.env.PLASMA_MANAGER_PPU_ALIAS = alias;
