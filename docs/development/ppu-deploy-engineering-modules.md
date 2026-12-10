# Retired engineering module SSH deployment

The former `scripts/ppu-deploy`, `scripts/ppu_deploy.py`, and `scripts/ppu_deploy_target.py` entrypoints were removed in DSA-01 PR-D. They are not current operator commands or fallbacks for a failed Bootstrap transaction.

Use the existing Manager Bootstrap route through `plasmactl ppu bundle` for a qualified Bundle v3, or `plasmactl ppu update` for a full Runtime Kit. Both need an exact archive SHA-256 and a new exclusive journal; reconcile unknown outcomes read only. The PPU independently enforces its deployment lock, target and resource admission, Root guards, and recovery. A source-only PR does not authorize deployment or hardware activity.

Historical design and evidence remain in [single-entry convergence](../architecture/ppu-unified-deployment-gate1.md); those records do not reactivate the removed SSH tool.
