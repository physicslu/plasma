# Modbus TCP adapter

How the Owner lets one PLC reach PLASMA. **Off by default**: no installer or update
starts, enables or copies any of this. **Mock PPUs only**, until AF-06. The builder
of the PLC program needs the [register map](../development/modbus-register-map.md).

## The network is the lock

Modbus has no login and no encryption. Whoever reaches the port with the address
of the PLC can speak as the PLC. So, before the first start:

1. Give the PLC a network interface or a VLAN of its own on the Controller host,
   with a fixed private address and **no gateway**. No other device on it.
2. No routing: `sysctl net.ipv4.ip_forward` is 0, and no router forwards a port to
   this address. The adapter refuses public addresses but cannot see a router.
3. Let only the PLC reach the port, on this interface only. Example for
   `enp3s0`, `192.168.50.1` (this host) and `192.168.50.10` (the PLC):

   ```text
   # Linux, nftables
   table inet plasma_modbus {
       chain input {
           type filter hook input priority -10; policy accept;
           tcp dport 502 iifname "enp3s0" ip saddr 192.168.50.10 ip daddr 192.168.50.1 accept
           tcp dport 502 iifname != "lo" drop
       }
   }
   ```

   ```powershell
   # Windows: inbound is blocked unless a rule allows it
   New-NetFirewallRule -DisplayName "PLASMA Modbus" -Direction Inbound -Action Allow `
     -Protocol TCP -LocalPort 502 -LocalAddress 192.168.50.1 -RemoteAddress 192.168.50.10
   ```

4. Check from another device on the office network that port 502 does not answer.

macOS has no simple rule of this kind: use it there only for a Mock on loopback.

**What remains:** a forged address on the network of the PLC, and a taken-over
adapter. The adapter runs on the Controller host, where a program without a
credential is the local Owner. If that is not acceptable, run it on another box
with `--manager-url https://…` and the
[machine API](local-control-station.md#machines-on-other-hosts-af-01).

## Credential

One adapter serves one Handler. Its [credential](../development/plasma-manager.md)
has only the Sites of this machine and the actions `observe` and `submit`. It could
also create orders over REST, so keep the file as secret as any other.

## Linux service

One instance for each Handler, here `cell-1`:

```bash
sudo python3 -m venv /opt/plasma-modbus
sudo /opt/plasma-modbus/bin/pip install ./utilities/plasmactl
sudo useradd --system --no-create-home --shell /usr/sbin/nologin plasma-modbus
sudo install -d -m 0750 -g plasma-modbus /etc/plasma-modbus
sudo install -m 0600 -o plasma-modbus cell-1.token /etc/plasma-modbus/cell-1.token
sudo install -m 0644 utilities/plasmactl/systemd/plasma-modbus@.service /etc/systemd/system/
```

`/etc/plasma-modbus/cell-1.env`, on one line; the order of `--ppu` is the order of
the slots:

```text
ARGS=--manager-url http://127.0.0.1:18180 --listen 192.168.50.1:502 --client 192.168.50.10 --ppu ppu-01 --ppu ppu-02
```

The unit talks to nobody but this host until a drop-in names the PLC
(`sudo systemctl edit plasma-modbus@cell-1`):

```ini
[Service]
IPAddressAllow=192.168.50.10
```

```bash
sudo systemctl start plasma-modbus@cell-1      # `enable` only after commissioning
journalctl -u plasma-modbus@cell-1
```

- `link 1`: the Manager answers. `link 2`: it does not, with the reason. `link 3`:
  the credential is refused, expired or revoked.
- A new credential: replace the file with the same owner and mode, then restart.
  The PLC sees `UNAVAILABLE` for a moment and goes on.
- An update of PLASMA does not update `/opt/plasma-modbus`: run `pip install` again.
- To remove it: `systemctl disable --now`, then delete the unit, its drop-in,
  `/etc/plasma-modbus`, `/opt/plasma-modbus`, the user and the firewall table.

Elsewhere, start `plasmactl modbus serve` by hand. There is no Windows or macOS
service.

## Before the first IC

1. The PPU names (register map, section 7) agree with the labels at the machine.
2. For each Site: one IC, and the Site that the PLC shows is the socket that holds it.
3. Stop the adapter, the Manager and the PLC in turn, in the middle of a load. The
   PLC stops moving, and goes on without a second Job for the same IC.
4. The PLC's count of ICs in each bin agrees with the counts of the order.
