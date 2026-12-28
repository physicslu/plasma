"""sec.py (runs on GOS): what the HTTPS front must refuse. Every request must answer 400/401/403/404/405; 200 only where listed. Sends no valid Batch."""
import http.client,json,ssl,sys
from concurrent.futures import ThreadPoolExecutor
H,P="controller.example",8444; A=open("cell-a.token").read().strip(); B=open("cell-b.token").read().strip(); X=ssl.create_default_context(cafile="ca.crt")
def call(m,path,tok=None,body=None,hdr=()):
    c=http.client.HTTPSConnection(H,P,context=X,timeout=30); c.putrequest(m,path,skip_accept_encoding=True); h=dict(hdr); d=None if body is None else json.dumps(body).encode()
    if tok: h["Authorization"]="Bearer "+tok if not tok.startswith("RAW:") else tok[4:]
    if m=="POST": h.setdefault("Content-Type","application/json"); h["Content-Length"]=str(len(d or b""))
    for k,v in h.items(): c.putheader(k,v)
    c.endheaders(d); r=c.getresponse(); t=r.read().decode(errors="replace"); c.close()
    try: j=json.loads(t); code=(j.get("error") or {}).get("code")
    except (ValueError,AttributeError): j=None; code=None
    return r.status,code,j
NO=(400,401,403,404,405); T=[]
paths=["../manager/registry","%2e%2e/manager/registry","%252e%252e/manager/registry","programming/work-orders/%252e%252e/%252e%252e/%252e%252e/manager/registry","programming/work-orders/WO-1/site-cleared"]
for q in paths:
    for m in("GET","POST"):
        for n,t in(("none",None),("valid",A)): T.append((f"path {m} {q} credential {n}",m,"/api/machine/"+q,t,{} if m=="POST" else None,NO))
for q in("/","/api/manager/registry","/api/manager/fleet","/emode","/api/fleet"):
    for n,t in(("none",None),("valid",A)): T.append((f"outside the prefix {q} credential {n}","GET",q,t,None,NO))
sec=A.split(".",1)[1]
for n,t in(("missing",None),("made up","plasma_mc_hwq2-cell-a."+"A"*43),("unknown ID","plasma_mc_nobody."+sec),("other machine's ID","plasma_mc_hwq2-cell-b."+sec),("cut","plasma_mc_hwq2-cell-a."+sec[:-1]),("Basic","RAW:Basic b3duZXI6b3duZXI="),("empty Bearer","RAW:Bearer ")):
    T.append((f"credential {n} read","GET","/api/machine/fleet",t,None,(401,))); T.append((f"credential {n} write","POST","/api/machine/programming/starts",t,{"kind":"batch"},(401,)))
T.append(("credential in the query","GET","/api/machine/fleet?token="+A,None,None,(401,)))
i="0"*32
for m,q in(("POST",f"programming/batches/{i}/continue"),("POST",f"programming/batches/{i}/acknowledge"),("POST","registry"),("GET","registry"),("DELETE","registry/z2"),("GET","programming/profiles"),("POST","programming/profiles"),("POST","registry/z2/bootstrap/programming/runs/"+i+"/acknowledge"),("GET","ppus/z2/api/status"),("POST","programming/work-orders/WO-1/site-cleared")):
    T.append((f"Owner only {m} {q}",m,"/api/machine/"+q,A,{} if m=="POST" else None,NO))
T.append(("stop without the stop action","POST",f"/api/machine/programming/batches/{i}/stop",A,{"stop":"STOP_QUEUING"},(403,)))
T.append(("browser write","POST","/api/machine/programming/starts",A,{"kind":"batch"},(403,),{"Origin":"https://"+H}))
bad=0
def one(t):
    s,c,_=call(t[1],t[2],t[3],t[4],t[6] if len(t)>6 else ()); return t[0],s,c,s in t[5]
with ThreadPoolExecutor(6) as ex:
    for n,s,c,ok in ex.map(one,T): bad+=not ok; print("OK  " if ok else "FAIL",s,c,"|",n.replace(sec,"***"))
def scope(n,tok,targets,ops,want="machine_scope_denied"):
    global bad
    s,_,j=call("POST","/api/machine/programming/starts",tok,{"kind":"batch"}); sid=j["start"]["start_id"]
    s,c,_=call("POST","/api/machine/programming/batches",tok,{"icpn":"STM32F103C8T6","operations":ops,"targets":targets,"start_id":sid,"repeat":1,"retry_limit":0,"stop_policy":{"kind":"never"},"address":134217728,"length":1024})
    v,_,_=call("POST",f"/api/machine/programming/starts/{sid}/void",tok,{"void":"VOID_UNSTARTED_START"}); ok=s==403 and c==want and v==200; bad+=not ok; print("OK  " if ok else "FAIL",s,c,"void",v,"|",n)
scope("scope: Site 2 with a credential for Site 1",B,[{"ppu_alias":"z2","site_ids":[2]}],["erase"])
scope("scope: Sites 1 and 2 with a credential for Site 1",B,[{"ppu_alias":"z2","site_ids":[1,2]}],["erase"])
scope("scope: another PPU",A,[{"ppu_alias":"z9","site_ids":[1]}],["erase"])
s,c,j=call("GET","/api/machine/programming/batches/ab18c99932312a6730e9ca30266d9326",A); ok=s==404; bad+=not ok; print("OK  " if ok else "FAIL",s,c,"| Batch of the Owner is not visible")
s,c,j=call("GET","/api/machine/programming/history?date=2026-12-28",A); ok=s==200 and j["total"]==0; bad+=not ok; print("OK  " if ok else "FAIL",s,"| history shows none of the Owner's",None if j is None else j.get("total"),"records")
s,c,j=call("GET","/api/machine/fleet",B); x=[z["site_id"] for p in j["ppus"] for z in p["sites"]]; ok=x==[1]; bad+=not ok; print("OK  " if ok else "FAIL",s,"| fleet of cell B shows Sites",x)
print("checks",len(T)+6,"failed",bad); sys.exit(bool(bad))
