#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
tsc --target ES2022 --module commonjs --strict --outDir build src/simulator.ts src/catalog.ts
printf '{"type":"commonjs"}\n' > build/package.json
node --test tests/*.test.cjs
python -m unittest discover -s tests -v
