"""Join same-host process traces without changing the PLASMA TCP frame."""
import json
import sys
from pathlib import Path

def join(root):
    rows=[]
    for f in sorted(root.glob("trace-*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            rows.append(json.loads(line))
    if not rows or any(r.get("drop_total",0) for r in rows):
        raise ValueError("empty or incomplete trace; not RCA evidence")
    socket_map={}
    for r in rows:
        if r["event"]=="gateway_tcp_socket":
            key=tuple(tuple(t) for t in r["tcp"])
            socket_map.setdefault(key,[]).append(r)
    result=[]
    for r in rows:
        event=r["event"]
        if event.startswith("runtime_") and r.get("tcp") and all(r["tcp"]):
            key=tuple(tuple(t) for t in r["tcp"])
            c=[s for s in socket_map.get(key,[]) if abs(r["mono_ns"]-s["mono_ns"])<=30_000_000_000]
            if len(c)==1:
                r={**r,"rid":c[0]["rid"],"route":c[0]["route"]}
            else: r={**r,"unpaired":len(c)}
        result.append(r)
    return sorted(result,key=lambda r:r.get("mono_ns",0))
if __name__=="__main__":
    for row in join(Path(sys.argv[1])):
        print(json.dumps(row,sort_keys=True))
