import sys; sys.path.insert(0,"h"); import slow
try:
    slow.group("base",10,()); slow.group("s4k",5,("server",),w=4096); slow.group("s1k",5,("server",),w=1024); slow.group("all4k",5,slow.UNITS,w=4096)
    print("RUN1 END")
except slow.fi.Stop as e: print("STOP",e)
finally: print(slow.normal())
