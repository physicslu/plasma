import sys,os; sys.path.insert(0,"h"); import slow
from slow import batch,group,limit,normal,use,fi
G=sys.argv[1:]
try:
    if "lost" in G:   # A and B in turn, so every Batch has one B3 and one FPGA switch; ends on B
        batch("b3slow-01","A","txslow b3 600 20"); batch("b3slow-02","B","txslow b3 600 20"); batch("swslow-01","A","txslow switch 600 20"); batch("swslow-02","B","txslow switch 600 20")
    if "never" in G:
        batch("b3net-01","A","txnet b3 60",want="BLOCKED"); batch("b3net-next","A"); batch("swnet-01","B","txnet switch 60",want="BLOCKED"); batch("swnet-next","B")
    if "rstall" in G:
        for i in (1,2,3):
            print(limit(("server",),r=2048).strip());
            try: batch(f"rstall-{i:02d}","B",want="BLOCKED")
            finally: normal()
        batch("rstall-next","B")
    if "renew" in G: group("renew",2,("server",),w=4096,inj="netat 18 25",extra=("--repeat","4","--replace-ic","no"))
    if "adverse" in G:
        use("B"); fi.EXTRA=[]; print(limit(slow.UNITS,4096,sec=1500))
        for s in (dict(id="slow-cancel-01",kind="cancel",site=1,sites=[1],stage="program"),dict(id="slow-cancel-02",kind="cancel",site=2,sites=[2],stage="program"),dict(id="slow-killocd-01",kind="kill_openocd",site=1,sites=[1,2],stage="erase"),dict(id="slow-killocd-02",kind="kill_openocd",site=2,sites=[1,2],stage="erase"),
                  dict(id="slow-killserver-01",kind="kill_server",site=1,sites=[1,2],stage="program"),dict(id="slow-killserver-02",kind="kill_server",site=2,sites=[1,2],stage="program")): os.path.exists(f'runs/{s["id"]}/record.json') or fi.scenario({"group":"adverse",**s})
    if "all4k" in G: group("all4kb",5,slow.UNITS,w=4096)
    if "end" in G: group("end",5,())
    print("RUN2 END",G)
except fi.Stop as e: print("STOP",e)
finally: print(normal())
