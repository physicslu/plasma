# Runtime Policy

> Status: **Current policy** (Owner decision 2026-12-31, #2074). Not every package follows it yet; see the last section.

Every delivered PLASMA product manages its own runtimes. A user never installs, chooses or updates Python, Node.js or a package for PLASMA.

1. A product contains each runtime it needs to run. The Control Station needs **Python** (Manager, Mock PPU) and **Node.js** (Console/BFF, `server.js`). The PPU needs Python only; its Bootstrap may use the Python of the managed system image.
2. The repository fixes the exact version and SHA-256 of every runtime and package. A build that gets other bytes fails.
3. A product uses only its own runtime. It never searches `PATH`, Homebrew, pyenv, nvm or the system for one, and never changes them.
4. Install, start, upgrade, rollback and uninstall work without a network.
5. The ABI check, hash checks and fail-closed behaviour stay.
6. Platforms may use different binaries. Only the policy is common.
7. A platform is called supported only after acceptance on a real machine of that kind.

A source checkout is a development environment. `requires-python` in `pyproject.toml` and `plasmactl local-control-station` describe that environment, not a delivered product.

## Runtime lock

`release/product-runtimes.json` has the version, address and SHA-256 of the Python and Node.js for each platform.

- **Python:** `python-build-standalone` (Astral). python.org offers no Windows or macOS installer for the security releases of 3.12.
- **Node.js:** the official archives of nodejs.org. Only `node` and its license ship, not npm.
- **Licenses:** `controller/packaging/licenses/python-components.txt` has the licenses of the libraries in the Python.
- **Use:** Windows and macOS take both from this lock. Linux does not bring its runtimes yet. The PPU keeps its own locked Python (`scripts/build-z2-python-runtime.sh`).

```bash
python controller/packaging/tools/product-runtimes.py archive --output COPY     # own copy of all archives
python controller/packaging/tools/product-runtimes.py archive --platform windows-x86_64 --output COPY
```

A package builder takes only this copy (`--runtime-archives COPY`). It checks the SHA-256 of each archive and unpacks it itself, into the package. It accepts no unpacked runtime, because files on a disk do not prove where they come from. The build needs no network. Limits: the hash proves the bytes of the lock, not the publisher; there is no SBOM and no signature of the package yet.

To update: change version, address and SHA-256 (from the publisher's `SHA256SUMS` and `SHASUMS256.txt`), the license file, and the `node-version` of the packaging workflows. Then make a new own copy.

## Dependency locks

| Lock | Content |
|---|---|
| `software/python/requirements/controller.lock` | packages in the Control Station |
| `software/python/requirements/ppu.lock` | packages in the PPU Runtime |
| `software/python/requirements/build-backend.lock` | tools that build the PLASMA wheel |
| `controller/web/package-lock.json` | Console packages; installed with `npm ci` only |

`pyproject.toml` keeps the allowed ranges. The locks decide what is shipped. `ci-constraints.txt` has the same versions, so CI tests what is shipped.

## Update

There is no fixed schedule and no automatic update. The Owner decides when to update. An update is its own PR with the normal acceptance.

```bash
cd software/python
lock() { UV_CUSTOM_COMPILE_COMMAND="see docs/deployment/runtime-policy.md" uv pip compile \
  --universal --python-version 3.11 --generate-hashes --only-binary :all: --no-config \
  --default-index https://pypi.org/simple "$@"; }
lock pyproject.toml --extra controller --upgrade -o requirements/controller.lock
lock pyproject.toml --constraint requirements/controller.lock -o requirements/ppu.lock
printf 'setuptools>=68\nwheel\n' | lock - --upgrade -o requirements/build-backend.lock
```

Then give `ci-constraints.txt` the same versions. A test compares them.

## Open

- An offline Linux x86_64 package that brings the locked runtimes.
- The macOS package for Intel Macs: only Apple silicon is tested in CI.
- The Linux Python has a `_dbm` module with Berkeley DB (Sleepycat license, asks for source code). PLASMA does not use it; remove it before a Linux package ships.
- SBOM, vulnerability scan and dependency alerts; signing (separate decision).
