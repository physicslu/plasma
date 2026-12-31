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

- Pinned Python and Node.js runtimes for macOS and Linux; a Python source with security updates for Windows.
- An offline Linux x86_64 package.
- SBOM, vulnerability scan and dependency alerts; signing (separate decision).
