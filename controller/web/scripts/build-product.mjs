import { spawnSync } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

import { buildIdentityForVite } from "../build/build-identity.mjs";
import { patchVinextWindowsStaticAssets } from "./patch-vinext-windows-static-assets.mjs";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const projectRoot = resolve(scriptDir, "..");
const vinextPackagePath = resolve(projectRoot, "node_modules", "vinext", "package.json");
const vinextPackage = JSON.parse(readFileSync(vinextPackagePath, "utf8"));
const vinextBin =
  typeof vinextPackage.bin === "string" ? vinextPackage.bin : vinextPackage.bin?.vinext;
if (typeof vinextBin !== "string" || !vinextBin) {
  throw new Error("vinext package does not expose a vinext CLI entry point");
}

const patchedVinextRuntime = patchVinextWindowsStaticAssets(vinextPackagePath);
console.log(`Applied pinned vinext Windows static-asset compatibility patch: ${patchedVinextRuntime}`);

const vinextCli = resolve(dirname(vinextPackagePath), vinextBin);

// The optional isolated cache profile records the actual build provenance.
// No source SHA override, bundle rewriting or runtime lookup is allowed.
const componentBuild = process.env.PLASMA_COMPONENT_CACHE_BUILD === "1";
const provenance = componentBuild ? buildIdentityForVite({ mode: "build" }) : null;
if (componentBuild && (provenance.mode !== "build" || provenance.dirty ||
    provenance.source !== "git-checkout")) {
  throw new Error("Cacheable Console build requires a clean, actual Git checkout");
}
const result = spawnSync(
  process.execPath,
  [vinextCli, "build"],
  {
    cwd: projectRoot,
    env: {
      ...process.env,
      PLASMA_PRODUCT_BUILD: "1",
    },
    stdio: "inherit",
  },
);

if (result.error) {
  throw result.error;
}
if (result.status !== 0) {
  process.exit(result.status ?? 1);
}

if (componentBuild) {
  const after = buildIdentityForVite({ mode: "build" });
  if (JSON.stringify(after) !== JSON.stringify(provenance)) {
    throw new Error("Console source identity changed during build");
  }
  writeFileSync(resolve(projectRoot, "dist", "standalone", "console-build-provenance.json"),
    JSON.stringify(provenance, null, 2) + "\n", { flag: "wx" });
}
