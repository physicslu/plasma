"""make_plan.py : the locked list of scenarios. Stages rotate over erase / program / verify."""
import json
S=[]
def add(g,n,kind,site,sites,stage=None,**k): S.append(dict(id=f"{g}-{n:02d}",group=g,kind=kind,site=site,sites=sites,stage=stage,**k))
S.append(dict(id="P-00",group="P",kind="none",site=1,sites=[1,2],stage=None))   # tool check without a fault, not counted
S.append(dict(id="P-01",group="P",kind="none",site=1,sites=[1,2],stage=None))   # second tool check without a fault, not counted
sg=["program","erase","verify","program","verify"]
for n in range(1,6): add("F01",n,"net_now",1,[1,2],param=40,max_s=200)
for n in range(1,6): add("F02",n,"net_stage",1+(n%2),[1,2],sg[n-1],param=15)
for n in range(1,6): add("F03",n,"net_job",1,[1,2],param=25)
for n in range(1,6): add("F04",n,"cancel",1+((n+1)%2),[1+((n+1)%2)],sg[n-1])
for n in range(1,11): add("F09",n,"kill_openocd",1+(n%2),[1,2],["program","erase","verify"][n%3])
for n in range(1,6): add("F05",n,"stop_openocd",1+(n%2),[1,2],sg[n-1],max_s=700)
for n in range(1,6): add("F06",n,"kill_server",1,[1,2],sg[n-1])
for n in range(1,6): add("F07",n,"kill_worker",1,[1,2],sg[n-1])
for n in range(1,6): add("F14",n,"io",1,[1,2],param=4,max_s=240)
add("F08",1,"manager",1,[1],"program",next=[2]); add("F08",2,"manager",2,[2],"program",next=[],)
json.dump({"bundle":"bsw01-B","retry_limit":0,"scenarios":S},open("../scenarios.json","w"),indent=1); print(len(S))
