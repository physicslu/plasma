import sys; sys.path.insert(0,"h"); from slow import *
try:
    for i,(k,p) in enumerate((("A","b3"),("B","b3"),("A","switch"),("B","switch"))): batch(f"lost-{p}-{i%2+1:02d}",k,f"txslow {p} 300 30")
    print("RUN3 END")
except fi.Stop as e: print("STOP",e)
finally: print(normal())
