"""rest.py (runs on GOS, stdlib only): a machine client of the Machine REST API over HTTPS. One JSON line out. Nothing is resent unless the test says so.
batch BUNDLE SITES [ORDER REV SEQ] | dup START BUNDLE SITES | lost BUNDLE SITES | order ID TARGET BUNDLE | show ID | get PATH"""
import base64,hashlib,http.client,json,ssl,sys,time
H,P="controller.example",8444; X=ssl.create_default_context(cafile="ca.crt"); T=open("cell-a.token").read().strip(); A="/api/machine/"
def call(m,p,b=None,drop=False):
    c=http.client.HTTPSConnection(H,P,context=X,timeout=60); d=None if b is None else json.dumps(b).encode(); t=time.time()
    c.request(m,A+p,d,{"Authorization":"Bearer "+T,**({"Content-Type":"application/json"} if d else {})})
    if drop: time.sleep(1); c.sock.close()  # the Manager has it; its answer is never read
    if drop: return None,None,0
    r=c.getresponse(); j=json.loads(r.read()); c.close(); return r.status,j,round((time.time()-t)*1000,1)
def zipb(b): return open(f"bundles/bsw01-{b}.zip","rb").read()
def body(b,s): return {"icpn":"STM32F103C8T6","operations":["erase","program","verify"],"targets":[{"ppu_alias":"z2","site_ids":[int(x) for x in s.split(",")]}],"bundle_base64":base64.b64encode(zipb(b)).decode(),"retry_limit":0,"stop_policy":{"kind":"never"}}
def start(): return call("POST","programming/starts",{"kind":"batch"})[1]["start"]["start_id"]
def watch(o,bid):
    L=[]
    while True:
        s,j,ms=call("GET","programming/batches/"+bid); L.append(ms)
        if j["batch"].get("finished_at"): break
        time.sleep(.5)
    o.update(batch_id=bid,outcome=j["batch"]["outcome"],submitted_by=j["batch"].get("submitted_by"),status_ms=L); return o
a=sys.argv[1:]; o={}
if a[0]=="batch":
    b=body(a[1],a[2]); b["start_id"]=start()
    if a[3:]: b["work_order"]={"work_order_id":a[3],"revision":int(a[4]),"load_seq":int(a[5])}
    s,j,ms=call("POST","programming/batches",b); o=dict(http=s,start_id=b["start_id"],submit_ms=ms,error=j.get("error"))
    if s in(200,202): watch(o,j["batch"]["batch_id"])
elif a[0]=="dup":
    b=body(a[2],a[3]); b["start_id"]=a[1]; s,j,ms=call("POST","programming/batches",b); o=dict(http=s,error=j.get("error"),batch_id=(j.get("batch") or {}).get("batch_id"))
elif a[0]=="lost":
    b=body(a[1],a[2]); b["start_id"]=start(); call("POST","programming/batches",b,drop=True); seen=[]
    for k in range(60):   # the answer is lost: only ask what became of the start, send nothing again
        s,j,_=call("GET","programming/starts/"+b["start_id"]); r=j.get("reconciliation") or {}; seen.append(r.get("outcome") or r.get("state") or r.get("status")); bid=(r.get("batch") or {}).get("batch_id") or r.get("batch_id")
        if bid: break
        time.sleep(.5)
    o=dict(start_id=b["start_id"],reconcile=seen,reconciliation={k:v for k,v in r.items() if k!="batch"},found=bid)
    if bid: watch(o,bid)
elif a[0]=="order":
    s,j,ms=call("POST","programming/work-orders",{"work_order_id":a[1],"revision":1,"lot":"LOT-HWQ-2","icpn":"STM32F103C8T6","operations":["erase","program","verify"],"source_sha256":hashlib.sha256(zipb(a[3])).hexdigest(),"targets":[{"ppu_alias":"z2","site_ids":[1,2]}],"target_quantity":int(a[2]),"max_makeup":0}); o=dict(http=s,**j)
elif a[0]=="show": s,j,ms=call("GET","programming/work-orders/"+a[1]); o=dict(http=s,**j)
elif a[0]=="get": s,j,ms=call("GET",a[1]); o=dict(http=s,**j)
print(json.dumps(o))
