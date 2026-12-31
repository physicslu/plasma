# Linux Control Station Package

> Status: **Pilot**. Unsigned. Tested in CI on Ubuntu 22.04 and 24.04, x86_64; no other distribution is claimed.

One file installs the Control Station without a network. It brings the locked Python and Node.js ([Runtime Policy](runtime-policy.md)); the operator installs nothing. It needs x86_64, systemd and glibc 2.28 or later.

SWPC and other computers that build from source use [`plasmactl local-control-station`](local-control-station.md) instead. The installer refuses such a computer and changes nothing.

## Install, update, uninstall

```bash
sha256sum -c plasma-control-station-<release-id>-linux-x86_64.tar.gz.sha256
tar xzf plasma-control-station-<release-id>-linux-x86_64.tar.gz
sudo ./plasma-control-station-<release-id>-linux-x86_64/install.sh          # --user OPERATOR for another account
sudo /opt/plasma/control-station/current/bin/uninstall.sh
```

Then open `http://127.0.0.1:18000/`.

- **Update:** install the newer package the same way. A running Mock ends.
- **Failed update:** if the new release does not start, the previous one comes back by itself and the new one is removed.
- **Return to an earlier release:** install its package again. Data written by a newer release is not converted back.
- **Uninstall:** configuration and data of the operator stay.
- **Refused, with nothing changed:** a damaged package, a used port 18000 or 18180, another operator, another architecture.

## Files

| Place | Content |
|---|---|
| `/opt/plasma/control-station/releases/<release-id>/` | the release: `host-runtime/`, `runtime/`, `manager-venv/`, `SHA256SUMS`; owned by root |
| `/opt/plasma/control-station/current` | link to the active release |
| `/etc/systemd/user/plasma-cs-*.service` | `plasma-cs-manager`, `plasma-cs-console`, `plasma-cs-mock` |
| `~/.config/plasma/control-station/` | `manager.yaml`, `console.env` (selected PPU alias) |
| `~/.local/state/plasma/control-station/` | registry, Catalog, history, Mock |

Earlier releases stay in `releases/` until the uninstall.

## Services

They run as the operator and start with the computer, without a login (`loginctl enable-linger`; the uninstall switches it off again if the installer had switched it on).

```bash
systemctl --user status plasma-cs-manager plasma-cs-console
journalctl --user -u plasma-cs-manager
```

`NODE_OPTIONS`, `NODE_PATH`, `PYTHONHOME` and `PYTHONPATH` of the operator do not reach them. The built-in Mock has 8 PPUs x 8 Sites on `127.0.80.x`; it starts only from `/fleet/mock`.

## Build

The input is a verified Linux Common Release Format artifact ([runtime packaging](control-station-runtime-packaging.md)).

```bash
python3.12 -I controller/packaging/tools/product-runtimes.py fetch --platform linux-x86_64 --output RUNTIMES
python3.12 controller/packaging/tools/linux-control-station-package.py --release-artifact RELEASE.tar.gz \
  --output-dir OUTPUT --python-runtime-dir RUNTIMES/python --node-runtime-dir RUNTIMES/node
```

Left out of the Python: Tcl/Tk, `libpython`, ncurses, and `_dbm` with Berkeley DB, whose license asks for source code.

## Acceptance

The job `linux-package` in `.github/workflows/control-station-runtime.yml` runs `tools/qualification/linux-control-station-package-acceptance.py` on both Ubuntu versions. systemd denies every address but localhost to the installer and the services. It covers the refusals, installation, a Mock Batch, settings that would break a Python or Node.js (with a control), start without a login, a failed update that goes back, update, return, and uninstall.

It does not prove a real reboot, a customer's computer, a PPU, or IC programming.
