"""Multi-protocol candidate build verifier. No runtime or device operations."""
from pathlib import Path
import hashlib
import re
import xml.etree.ElementTree as ET

PROTOCOLS = ("swd", "uart", "spi", "iic")
PARTS = {"pynq-z2": "xc7z020clg400-1", "z7-lite": "xc7z010clg400-1"}

def require(condition, reason):
    if not condition:
        raise ValueError(reason)

def number(value):
    require(isinstance(value,str) and bool(value), "HWH_VALUE_MISSING")
    v = value.strip().lower().replace("_","")
    m = re.fullmatch(r"\d+'([hbd])([0-9a-f]+)",v)
    if m:
        return int(m[2], {"h":16,"b":2,"d":10}[m[1]])
    if v in ("true","false"):
        return int(v=="true")
    if len(v)==32 and set(v)<=set("01"):
        return int(v,2)
    try:
        return int(v,0)
    except ValueError:
        return int(v,10)

def sha(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size>0,
            "ARTIFACT_MISSING:"+path.name)
    return hashlib.sha256(path.read_bytes()).hexdigest()

def address_map(n, mask):
    require(n in (1,2,4) and 1<=mask<=15,"CONFIG_INVALID")
    result = {"opp_common":(0x43c03000,4096),
              "lt02_diag":(0x43c0f000,4096), "irq_ctrl":(0x43500000,65536)}
    for s in range(1,n+1):
        if mask&1:
            result[f"swd_site{s}"] = ([0x43c01000,0x43c02000,0x43c04000,0x43c05000][s-1],4096)
        for p,base,bit in (("uart",0x43100000,2),("spi",0x43200000,4),
                           ("iic",0x43300000,8),("gpio",0x43400000,0)):
            if not bit or mask&bit:
                result[f"{p}_site{s}"]=(base+(s-1)*65536,65536)
    return result

def parameters(module):
    return {p.get("NAME"):p.get("VALUE") for p in module.iter("PARAMETER")}

def verify(hwh,n,mask,image_id,source):
    root=ET.parse(hwh).getroot()
    modules={m.get("INSTANCE"):m for m in root.iter("MODULE")}
    expected=address_map(n,mask)
    required=set(expected)|{"ps7_0","root_axi","reset_100m"}
    require(required<=set(modules),"HWH_MODULE_MISSING:"+str(sorted(required-set(modules))))
    protocol_cells={m for m in modules if re.fullmatch(r"(swd|uart|spi|iic|gpio)_site\d+",m or "")}
    require(protocol_cells==set(expected)-{"opp_common","lt02_diag","irq_ctrl"},
            "HWH_DISABLED_OR_MISSING_IP")
    mapped={}
    for item in root.iter("MEMRANGE"):
        if item.get("MASTERBUSINTERFACE")!="M_AXI_GP0":
            continue
        name=item.get("INSTANCE")
        require(name not in mapped,"HWH_DUPLICATE_REGION")
        lo=number(item.get("BASEVALUE")); hi=number(item.get("HIGHVALUE"))
        mapped[name]=(lo,hi-lo+1)
    require(mapped==expected,"HWH_REGION_MISMATCH:"+str(mapped))
    p=parameters(modules["opp_common"])
    for key,value in (("IMAGE_ID",int(image_id,16)),("BUILD_ID",int(source[:32],16)),
                      ("CAPABILITIES",mask),("SITE_PRESENT",(1<<n)-1),("SITE_READY",0)):
        require(number(p.get(key))==value,"HWH_COMMON_PARAM_MISMATCH:"+key)
    for s in range(1,n+1):
        p=parameters(modules[f"gpio_site{s}"])
        for bit,kind in enumerate(PROTOCOLS):
            require(number(p.get("ENABLE_"+kind.upper()))==(mask>>bit)&1,
                    "HWH_ROUTE_MASK_MISMATCH")
        if mask&1:
            p=parameters(modules[f"swd_site{s}"])
            require(number(p.get("SITE_ID"))==s and
                    number(p.get("SITE_BASE_ADDRESS"))==expected[f"swd_site{s}"][0],
                    "HWH_SWD_ABI_ADDRESS_MISMATCH")
    return mapped

def bit_to_bin(data, target):
    # Same reviewed Zynq word-swap + NOP format as the existing SWD image.
    expected=PARTS[target][2:].split("-")[0].encode()
    pos=2+int.from_bytes(data[:2],"big")
    require(data[2:pos]==bytes.fromhex("0ff00ff00ff00ff000") and data[pos:pos+2]==b"\0\1",
            "BIT_HEADER_INVALID")
    pos+=2
    for tag in b"abcd":
        require(data[pos:pos+1]==bytes([tag]),"BIT_TAG_INVALID")
        length=int.from_bytes(data[pos+1:pos+3],"big")
        pos+=3
        require(length>0 and pos+length<=len(data),"BIT_LENGTH_INVALID")
        if tag==ord("b"):
            require(data[pos:pos+length].rstrip(b"\0")==expected,"BIT_PART_MISMATCH")
        pos+=length
    require(data[pos:pos+1]==b"e","BIT_PAYLOAD_TAG_MISSING")
    length=int.from_bytes(data[pos+1:pos+5],"big");pos+=5
    require(length>0 and length%4==0 and pos+length==len(data),"BIT_PAYLOAD_INVALID")
    p=data[pos:]
    binary=b"".join(p[i:i+4][::-1] for i in range(0,len(p),4))+bytes.fromhex("00000020")
    require(bytes.fromhex("665599aa") in binary[:256],"BIN_SYNC_MISSING")
    return binary
