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

def address_map(n, mask, programmable=False):
    require(n in (1,2,4) and 1<=mask<=15,"CONFIG_INVALID")
    result = {"opp_common":(0x43c03000,4096),
              "lt02_diag":(0x43c0f000,4096), "irq_ctrl":(0x43500000,65536)}
    for s in range(1,n+1):
        if mask&1:
            result[f"swd_site{s}"] = ([0x43c01000,0x43c02000,0x43c04000,0x43c05000][s-1],4096)
        for p,base,bit in (("uart",0x43100000,2),("spi",0x43200000,4),
                           ("iic",0x43300000,8),("gpio",0x43400000,0)):
            if not bit or mask&bit:
                name = "spi_bus" if p == "spi" and programmable else p
                result[f"{name}_site{s}"]=(base+(s-1)*65536,65536)
        if programmable and mask&4:
            result[f"clkdiv_site{s}"]=(0x43600000+(s-1)*65536,4096)
    return result

def parameters(module):
    return {p.get("NAME"):p.get("VALUE") for p in module.iter("PARAMETER")}

def verify(hwh,n,mask,image_id,source,programmable=False):
    root=ET.parse(hwh).getroot()
    modules={m.get("INSTANCE"):m for m in root.iter("MODULE")}
    expected=address_map(n,mask,programmable)
    required=set(expected)|{"ps7_0","root_axi","reset_100m"}
    require(required<=set(modules),"HWH_MODULE_MISSING:"+str(sorted(required-set(modules))))
    protocol_cells={m for m in modules if re.fullmatch(r"(swd|uart|spi|iic|gpio|spi_bus|clkdiv|spi_cross)_site\d+",m or "")}
    expected_cells=set(expected)-{"opp_common","lt02_diag","irq_ctrl"}
    if programmable and mask&4:
        expected_cells |= {f"{kind}_site{s}" for s in range(1,n+1) for kind in ("spi","spi_cross")}
    require(protocol_cells==expected_cells,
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
                      ("CAPABILITIES",mask | (16 if programmable and mask&4 else 0)),("SITE_PRESENT",(1<<n)-1),("SITE_READY",0)):
        require(number(p.get(key))==value,"HWH_COMMON_PARAM_MISMATCH:"+key)
    for s in range(1,n+1):
        p=parameters(modules[f"gpio_site{s}"])
        for bit,kind in enumerate(PROTOCOLS):
            require(number(p.get("ENABLE_"+kind.upper()))==(mask>>bit)&1,
                    "HWH_ROUTE_MASK_MISMATCH")
        if programmable and mask&4:
            spi=parameters(modules[f"spi_site{s}"])
            cc=parameters(modules[f"spi_cross_site{s}"])
            div=parameters(modules[f"clkdiv_site{s}"])
            for key, value in (("C_SCK_RATIO",2),("Async_Clk",0),("C_FIFO_DEPTH",256)):
                # Vivado HWH parameter spelling is case insensitive.
                actual={k.lower():v for k,v in spi.items()}
                require(number(actual.get(key.lower()))==value,"HWH_SPI_CONFIG_MISMATCH:"+key)
            require(number(cc.get("ACLK_ASYNC"))==1,"HWH_SPI_CROSSING_MISMATCH")
            require(number(div.get("AXI_BASE_ADDRESS"))==expected[f"clkdiv_site{s}"][0],
                    "HWH_SPI_DIVIDER_ADDRESS_MISMATCH")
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

# Root policy names (pl/hil/fpga_image_guard.MMIO_RESOURCES) of each HWH slave.
# The Manifest names resources only; geometry and identity stay Root facts.
POLICY_NAMES = {"opp_common": "opp-common-v1", "lt02_diag": "lt02-diag-v1",
                "irq_ctrl": "irq-intc-v1"}
for _s in (1, 2, 3, 4):
    POLICY_NAMES.update({f"swd_site{_s}": f"swd-v5-site{_s}",
                         f"uart_site{_s}": f"uart16550-site{_s}",
                         f"spi_site{_s}": f"quad-spi-site{_s}",
                         f"spi_bus_site{_s}": f"quad-spi-site{_s}",
                         f"clkdiv_site{_s}": f"spi-clock-site{_s}",
                         f"iic_site{_s}": f"axi-iic-site{_s}",
                         f"gpio_site{_s}": f"pin-router-site{_s}"})


def image_manifest(n, mask, source, bin_sha256, programmable=False):
    """Deployable plasma.fpga.image.v1 candidate for one PYNQ-Z2 build.

    Same schema as the SWD-v5 image (no parallel schema). The Root parser is
    the authority; this only derives the Root-policy resource selection.
    """
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from pl.hil import fpga_image_guard as guard
    require(re.fullmatch(r"[0-9a-f]{40}", source or "") is not None, "SOURCE_SHA_INVALID")
    require(re.fullmatch(r"[0-9a-f]{64}", bin_sha256 or "") is not None, "BIN_SHA_INVALID")
    require(not programmable or mask&4, "SPI_CLOCK_WITHOUT_SPI")
    names = [POLICY_NAMES[k] for k in sorted(address_map(n, mask, programmable))]
    policy = {name: guard.MMIO_RESOURCES[name] for name in names}
    require(all((guard.MMIO_RESOURCES[POLICY_NAMES[k]][2:4]) == v
                for k, v in address_map(n, mask, programmable).items()), "POLICY_ADDRESS_DRIFT")
    low = min(item[2] for item in policy.values())
    span = max(item[2] + item[3] for item in policy.values()) - low
    common = policy["opp-common-v1"][2] - low
    words = sorted([item[2] - low + off, word, 0xFFFFFFFF]
                   for item in policy.values() for off, word in item[4])
    words.append([common + 0x30, (1 << n) - 1, 0xFFFFFFFF])
    if programmable:
        words.append([common + 0x28, 0x10, 0x10])
    namespace = "plasma-multi-v4" if programmable else "plasma-multi-v3"
    tag = f"{n}s-m{mask}-{source[:12]}"
    return {
        "schema": "plasma.fpga.image.v1",
        "image_id": f"{namespace}-pynq-z2-{tag}",
        "board_id": "pynq-z2", "fpga_part": PARTS["pynq-z2"],
        "soc_compatible": "xlnx,zynq-7000",
        "firmware_name": f"plasma-multi-pynq-z2-{tag}.bin",
        "firmware_sha256": bin_sha256,
        "recovery_name": guard.GOLDEN_RECOVERY_NAME,
        "recovery_sha256": guard.GOLDEN_RECOVERY_SHA256,
        # SWD driver ABI v5 stays the image ABI (B2 driver compatibility).
        "abi_version": 0x00050001,
        "abi_offset": policy["swd-v5-site1"][2] - low,
        "identity_words": words,
        "site_bitmap": (1 << n) - 1, "site_bitmap_offset": common + 0x30,
        "axi_base": low, "axi_bytes": span,
        "owner_base": 0x43C00000, "owner_bytes": 0x10000,
        "mmio_resources": names,
        "expected_uio": {"backend": "devmem",
                         "platform_node": "43c00000.audio-codec-ctrl",
                         "driver": "uio_pdrv_genirq",
                         "maps": [[0x43C00000, 0x10000]],
                         "runtime": "suspended"},
    }


def fpga_bundle(build, source, n, mask, out):
    """Re-verify a PYNQ-Z2 host build and write its FPGA-only Bundle v3.

    BIN is re-derived from the BIT and must equal the build's BIN; HWH is
    re-verified; the paired Manifest must pass the Root parser and HWH map.
    Returns the receipt. No device access; never an authorization to load.
    """
    import io, json, sys, zipfile
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from pl.hil.fpga_image_root import parse_image_manifest_bytes, validate_hwh_bytes
    art = Path(build) / "artifacts"
    hwh, bit, binary = art / "system.hwh", art / "system_wrapper.bit", art / "system_wrapper.bin"
    host = json.loads((art / "plasma-image-manifest.json").read_text())
    require(host.get("source_sha") == source and host.get("target") == "pynq-z2" and
            host.get("sites") == n and host.get("mask") == mask and
            host.get("vivado_exit_code") == 0 and
            host.get("artifact_hashes") == {p.name: sha(p) for p in (hwh, bit, binary)},
            "HOST_BUILD_RECEIPT_MISMATCH")
    programmable = host.get("programmable_spi", False)
    require(type(programmable) is bool and (not programmable or mask&4), "HOST_BUILD_SPI_CLOCK_FLAG_INVALID")
    namespace = "plasma-multi-v4" if programmable else "plasma-multi-v3"
    image_id = hashlib.sha256(f"{namespace}:pynq-z2:{n}:{mask}".encode()).hexdigest()[:32]
    require(host.get("image_id") == image_id, "HOST_BUILD_IMAGE_ID_MISMATCH")
    verify(hwh, n, mask, image_id, source, programmable=programmable)
    require(bit_to_bin(bit.read_bytes(), "pynq-z2") == binary.read_bytes(), "BIN_NOT_FROM_BIT")
    manifest = image_manifest(n, mask, source, sha(binary), programmable=programmable)
    raw = (json.dumps(manifest, indent=1) + "\n").encode()
    validate_hwh_bytes(hwh.read_bytes(), parse_image_manifest_bytes(raw))
    pkg = f"multi-pynq-z2-{n}s-m{mask}-{source[:12]}"
    files = {f"payload/packages/{pkg}/fpga/{manifest['firmware_name']}": binary.read_bytes(),
             f"payload/packages/{pkg}/fpga/system.hwh": hwh.read_bytes(),
             f"payload/packages/{pkg}/fpga/plasma-image-manifest.json": raw}
    bundle = {"schema": "plasma.ppu.bundle.v3", "name": f"plasma-multi-pynq-z2-{n}s-m{mask}",
              "version": "1.0.0", "purpose": "programming", "source_commit": source,
              "target": {"platform": "linux-armv7", "board": "pynq-z2",
                         "fpga_part": PARTS["pynq-z2"]},
              "packages": [{"id": pkg, "kind": "fpga-image",
                            "version": f"1.0.0-{source[:12]}", "requires": [],
                            "files": [{"path": p, "sha256": hashlib.sha256(b).hexdigest(),
                                       "size": len(b), "executable": False}
                                      for p, b in files.items()]}],
              "actions": ["install", "verify"]}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo("manifest.json", (2026, 1, 1, 0, 0, 0)),
                   json.dumps(bundle, indent=1, sort_keys=True))
        for path, data in files.items():
            z.writestr(zipfile.ZipInfo(path, (2026, 1, 1, 0, 0, 0)), data,
                       compress_type=zipfile.ZIP_DEFLATED)
    out = Path(out)
    require(not out.exists(), "BUNDLE_OUTPUT_EXISTS")
    out.write_bytes(buffer.getvalue())
    return {"bundle": str(out), "bundle_sha256": sha(out), "package_id": pkg,
            "image_id": manifest["image_id"], "firmware_name": manifest["firmware_name"],
            "bin_sha256": manifest["firmware_sha256"],
            "hwh_sha256": sha(hwh), "bit_sha256": sha(bit),
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "common_image_id": image_id, "source_sha": source,
            "deployment_authorized": False}


if __name__ == "__main__":
    import argparse, json
    p = argparse.ArgumentParser(description="FPGA-only Bundle v3 from a verified PYNQ-Z2 host build")
    p.add_argument("--build", required=True)
    p.add_argument("--source-sha", required=True)
    p.add_argument("--sites", type=int, required=True)
    p.add_argument("--mask", type=int, required=True)
    p.add_argument("--output", required=True)
    a = p.parse_args()
    print(json.dumps(fpga_bundle(a.build, a.source_sha, a.sites, a.mask, a.output),
                     indent=1, sort_keys=True))
