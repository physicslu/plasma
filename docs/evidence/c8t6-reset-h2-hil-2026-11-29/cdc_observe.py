"""Read-only USB CDC observation of both Blue Pills on SWPC: presence, enumeration time, bytes in a window."""
import json, os, sys, time, termios, select
from pathlib import Path
SERIALS = {"8D8C067A5749": "site2?", "4997124A3133": "other"}
window = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
out = {"at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
for serial, tag in SERIALS.items():
    link = Path(f"/dev/serial/by-id/usb-PLASMA_Lab_PLASMA_Blue_Pill_CDC_v0.1_{serial}-if00")
    entry = {"tag": tag, "present": link.exists()}
    if link.exists():
        dev = os.path.realpath(link)
        entry.update(dev=dev, enumerated=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(os.stat(dev).st_ctime)))
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
            attrs = termios.tcgetattr(fd); attrs[3] &= ~(termios.ICANON | termios.ECHO); termios.tcsetattr(fd, termios.TCSANOW, attrs)
            data, end = b"", time.monotonic() + window
            while time.monotonic() < end:
                r, _, _ = select.select([fd], [], [], 0.2)
                if r:
                    try: data += os.read(fd, 4096)
                    except BlockingIOError: pass
            os.close(fd)
            entry.update(bytes=len(data), sample=data[:120].decode("ascii", "replace"))
        except OSError as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
    out[serial] = entry
print(json.dumps(out))
