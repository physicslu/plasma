# PPU and programming operator CLI

The canonical operator entrypoint is `scripts/plasmactl`.

- `plasmactl program` submits one Manager-owned Batch with one Start ID and a new durable journal. `program reconcile` observes an unknown submission without resending it.
- `plasmactl ppu update` uploads one exact full PS Runtime Kit to a registered PPU through the Manager Bootstrap API. It requires `--ppu`, `--sha256`, and a new `--journal`; use `--kit` for a local archive or the trusted CI artifact handoff with `--source-sha`. Normal Update sends no device identity parameters. First install retains its separate identity inputs.
- `plasmactl ppu bundle` uploads an exact Bundle v3 through the same Manager route. B2 admission is checked before an explicit B3 activation. `--admit-only` stops after B2; `--fpga-load` requests FPGA load only under separate hardware authorization.
- `plasmactl ppu status` reads the Manager's paired Bootstrap status. `plasmactl ppu reconcile --journal FILE` correlates the exact upload and transaction after an unknown response. Never resubmit an unknown operation.

The retired `scripts/plasma_program.py` and `scripts/ppu-deploy` entrypoints are not deployment fallbacks. The Manager, Bootstrap Coordinator, PPU deployment lock and journal, Site ownership, Root guards, and recovery controls remain authoritative. Host tests and CI do not prove a physical deployment or DUT result. Gate 2 is required before merge; deployment and hardware operation require their own authorization.
