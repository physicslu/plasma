"""Exact STM32F3 source-only qualification for the unified OpenOCD engine.

Only explicitly reviewed cohorts may contribute L2. Acquisition receipts and
candidate routes alone never confer programming qualification.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import Counter
from copy import deepcopy
from pathlib import Path

VENDOR = "STMicroelectronics"
PACKET = "data/ic-support/research/stm32f3-qualification-candidates-v1.json"
LOCK = "data/ic-support/research/stm32f3-review-lock-v1.json"
CATALOG = "data/device-catalog/research/stm32f3-commercial-icpn.csv"
CFG = "tcl/target/stm32f3x.cfg"
BATCHES = {"F3-B1": 73, "F3-B2": 67, "F3-B3": 38, "F3-B4": 14}
IDS = {"0x439": 42, "0x438": 36, "0x422": 47, "0x446": 39, "0x432": 28}
SIZES = (16, 32, 64, 128, 256, 384, 512)
OPERATIONS = ("probe", "erase", "program", "read", "verify")
REVIEWED_COHORTS = {"STM32F302_low": 14, "STM32F301": 24, "STM32F302_mid": 21, "STM32F303_mid": 23, "STM32F373": 23, "STM32F303_low": 11, "STM32F303_high": 22, "STM32F302_high": 16, "STM32F328": 1, "STM32F358": 3, "STM32F398": 1, "STM32F318": 4, "STM32F378": 5, "STM32F334": 24}
GEOMETRY_PROFILES = {size: f"data/ic-support/profiles/memory-geometry/stm32f3-{size}k-2kpage-v1.json"
                     for size in (16, 32, 64, 128, 256, 384, 512)}
REVIEWED_PROFILE_BLOBS = {
    "data/ic-support/profiles/programming/stm32f3-f334x4x6x8-flash-v1.json": "196a9b5f24020d74d5f44f4642790e939a90ef25",
    "data/ic-support/profiles/memory-geometry/stm32f3-16k-2kpage-v1.json": "ea0dcf721447190671971e757756109ac85913bc",
    "data/ic-support/profiles/programming/stm32f3-f318x8-flash-v1.json": "b736da286f0d6af103b3346f0c4e183d17d4a931",
    "data/ic-support/profiles/programming/stm32f3-f378xx-flash-v1.json": "353eb7cc6f5832bf6b846079d24b65d8b44a848a",
    "data/ic-support/profiles/programming/stm32f3-f328c8-flash-v1.json": "5d0819bbea4a83a003f04eda34f1d46afd5b24fc",
    "data/ic-support/profiles/programming/stm32f3-f358xc-flash-v1.json": "7bca39191715be4d6c044ee35f0a06a33010955f",
    "data/ic-support/profiles/programming/stm32f3-f398ve-flash-v1.json": "e722144f95ba22feda22103356086b15cf5468e7",
    "data/ic-support/profiles/programming/stm32f3-f302xde-flash-v1.json": "5d31e6eadf7283298af9aad608d71673e34cb195",
    "data/ic-support/profiles/programming/stm32f3-f303x6x8-flash-v1.json": "e97afe9e02a67449192c5df2e675ec47ce9bdfc4",
    "data/ic-support/profiles/programming/stm32f3-f303xde-flash-v1.json": "df16019a4c327d69314523fce3a6515026b584a8",
    "data/ic-support/profiles/memory-geometry/stm32f3-384k-2kpage-v1.json": "573ffdda36fc488639cd35d16a2e26f9b95107db",
    "data/ic-support/profiles/memory-geometry/stm32f3-512k-2kpage-v1.json": "61fd37d02e53ba5e9fc8ef2d365415276207de6b",
    "data/ic-support/profiles/programming/stm32f3-f373xx-flash-v1.json": "e6bc5b6e8d16360c43ad7a8e358958006a28415e",
    "data/ic-support/profiles/programming/stm32f3-f302x6x8-flash-v1.json": "222ec6a190945c0546cd33e3a08cf3343dd8ab46",
    "data/ic-support/profiles/memory-geometry/stm32f3-32k-2kpage-v1.json": "f087619baeb7061dd6ac1ac1b42c9c93271649d9",
    "data/ic-support/profiles/memory-geometry/stm32f3-64k-2kpage-v1.json": "059dacf20e8b36880119d8b1daa41c4467e61032",
    "data/ic-support/profiles/programming/stm32f3-f301x6x8-flash-v1.json": "0a16f5ac875edea90547ac04701294f7d079896f",
    "data/ic-support/profiles/programming/stm32f3-f302xbc-flash-v1.json": "31f55535a10f86ef7fa44ae0ac3287de237649a9",
    "data/ic-support/profiles/programming/stm32f3-f303xbc-flash-v1.json": "53866a3061d37eb043ad18815fa05ee45f4ced4c",
    "data/ic-support/profiles/memory-geometry/stm32f3-128k-2kpage-v1.json": "654ac8cfafc89c9e06bdcd0dcb51f45e6f5a373b",
    "data/ic-support/profiles/memory-geometry/stm32f3-256k-2kpage-v1.json": "85b860677f64bee795176ee782f52e4af6f588e0"
}
REVIEWED_DOC_HASHES = {
    "rm0364": "c4b6095b6dd3979837a2eccce322e9c4b070241b946584e1b0e0a64008a4985f",
    "ds_f334": "4727fd8b6c87c9e0780998ac347f98900e6f1573e534780b405584b38acafbf9",
    "errata_09": "d67b5cc928e38c283cad8620bf48682d4218320a06da9173dd58efdde35f5d7e",
    "ds_f318": "a196eb7f78058d3fc7217d80b8969ca399ab0bfc5837df466a6f456bb6aa5c6b",
    "errata_08": "0d363d086d6bab6d639ed2121965af8f1a85179d7cbe69658ea578045436129a",
    "ds_f378": "ef866d6cd48344342840d8d703b77091d4895eefd257379dd9ff8cccb31dbdbb",
    "errata_02": "9d5afff8af0af1b463b7eb53ee0c9aca7047e4e53b41868e833b3c9efdee1f9c",
    "ds_f328": "4cc67cea34d0e0855bc426938aca2d3dc1010effbf8aa998a47682bf8da89a3b",
    "errata_10": "f8b8f59141b471c6436945b51be1e3d2c13487d0aeb802afab93d55565a29d21",
    "ds_f358": "a43070cb13b2b19539d869ed225457e72a4218714cb484ea80d13e84e11e630e",
    "errata_04": "0df0d2ffa697a6dd15aa8a0d03ace8f72a046ad291cbcb06d1078f690f98f012",
    "ds_f398": "c4b4910e869f8a359db2c40fd6f9efb13162ed0d54768e58accf5d6dcf05b66d",
    "errata_13": "155e459a99dba0822f52ed550588288fbd7f52d152e71f4c723fe05e6251d414",
    "ds_f302_high": "9adaf87c56f80b2f997aec465b921ab798d9b878752a5b190b32b6032f770f22",
    "errata_12": "7968ea3e9fcc7a96b06962bd9c81af752873aa2d533eaf65f207bb11548b2417",
    "ds_f303_low": "a2ef8412ae529745ef0a2ef0b77484e9b0156724e7cf10fc3f357101d0767f11",
    "errata_06": "45f4c65267856101c30b8e7db8d6cc242bb511cc8ec76d9d18668487b52474f5",
    "ds_f303_high": "5009ea08fac5eb658a49a2a777342f76ddcb94a3277eef398f944872f647062c",
    "errata_11": "cdee5ab39c850ad8f5758c8ea0d753cf6e9ccf337c65118adea0f0991a93ccad",
    "rm0313": "ac19ca36a6d134701ba7ee587df82cea19d9aca38d9e4f4ce671c93915a67387",
    "ds_f373": "fd00ebf096b21764702ea8171724732890f01b884834bfa6f42ed2853a305866",
    "errata_00": "188a891b7d121e1996ab509444759faf730f5be8548c3ebea91acfbd504f9c0d",
    "rm0365": "0304bf90c9dd9efc89e0072b0c41b5c408e5b09bf00c9901dbacc4887d2bda3b",
    "ds_f302_low": "4a5d8aab2b0eafd345193dee19b630b19c3f3897642b211f4e8220b60d8ce240",
    "errata_07": "b4f76595c1d76626e8898a4096d94fd2d4ade87c98720dd8489c58574be32a59",
    "rm0366": "5ee49c8c5a61b1e993d840f886026ed5378993b5aee48dd3b935ece73d8d9d99",
    "ds_f301": "9ae9edf84cf1c039e26a373c9211f84081a3a587e4006f457aed1c822e16f769",
    "errata_05": "d7b35d1bdbc28f2607ff640ebfaa4f4189bd459b80c0188cfc003b8de4120f31",
    "ds_f302_mid": "10a072d58aca58c4a34a9013d9c3a32b333dfeaa677222e4784cfd22275483af",
    "errata_03": "7bd37aeee47a5c78db5b7bc8f473dea12842c5244081002ac4b662cbc1be0512",
    "rm0316": "0d4efd7c5fc50c56635a45e6bb20c7ad1709aac7d5adbb7a5c691f58bd93f124",
    "ds_f303_mid": "46c415ce4e7e8ebdf8b2e7aff3e5c8735ee8f565064ab45d13604b94f5074528",
    "errata_01": "4d118005fdf1d2d847cc82033463cfca80b2eae2bc42e352aea4cd00eb1492cf"
}
REVIEWED_COHORT_EVIDENCE = {
    "STM32F334": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f334x4x6x8-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-16k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-32k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-64k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1001"
        ],
        "pin_routes": {
            "LQFP/32": [
                "23",
                "24"
            ],
            "UFQFPN/32": [
                "23",
                "24"
            ],
            "LQFP/48": [
                "34",
                "37"
            ],
            "LQFP/64": [
                "46",
                "49"
            ],
            "WLCSP/49": [
                "C2",
                "A1"
            ]
        },
        "source_ids": [
            "rm0364",
            "ds_f334",
            "errata_09"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 2.4–3.6 V is a conservative qualification subset of the datasheet range, VDDA >= VDD; target clock and flash wait states valid",
            "12 KiB work area within 12 KiB main SRAM; no CCM or work-area enlargement; halted exclusive loader scope",
            "ES0258 2.1.2-2.1.4: SWD only, no CCM, halt/reset user code and exclude concurrent CPU/DMA flash access",
            "REV_ID 0x1001 only: manufacturer die-438 PCN corroboration plus RM0316 Rev Z mapping, not a direct F334 numeric table; reject 0x1000 and all other/unverified revisions",
            "No installed runtime enforcement claim"
        ]
    },
    "STM32F318": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f318x8-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-64k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1001"
        ],
        "pin_routes": {
            "UFQFPN/32": [
                "23",
                "24"
            ],
            "LQFP/48": [
                "34",
                "37"
            ],
            "WLCSP/49": [
                "B3",
                "A1"
            ]
        },
        "source_ids": [
            "rm0366",
            "ds_f318",
            "errata_08"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 1.656-1.944 V; SWD I/O matches VDD; no external VPP",
            "12 KiB work area within 16 KiB main SRAM; exclusive halted loader; no enlargement",
            "VDDA 1.65-3.6 V, >= VDD, supplied first; NPOR held low when VDDA applied, release high impedance after VDD stable",
            "NPOR pins UFQFPN32=30, LQFP48=20, WLCSP49=G3",
            "No low-power transitions or unrelated peripheral activity",
            "No installed runtime enforcement or physical programming claim"
        ]
    },
    "STM32F378": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f378xx-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-256k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x2000"
        ],
        "pin_routes": {
            "LQFP/48": [
                "34",
                "37"
            ],
            "LQFP/64": [
                "46",
                "49"
            ],
            "LQFP/100": [
                "72",
                "76"
            ],
            "UFBGA/100": [
                "A11",
                "A10"
            ],
            "WLCSP/66": [
                "C4",
                "A1"
            ]
        },
        "source_ids": [
            "rm0313",
            "ds_f378",
            "errata_02"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 1.656-1.944 V; SWD I/O matches VDD; no external VPP",
            "12 KiB work area within 32 KiB main SRAM; exclusive halted loader; no enlargement",
            "VDDA 1.65-3.6 V, >= VDD and VDDSD rails; power VDDA before VDD and before or with VDDSD12/VDDSD3",
            "VDDSD12 and VDDSD3 2.2-3.6 V; VDDSD3 before or simultaneous with VDDSD12; VREFSD+ below VDDSD3; all fitted supply and ground pins connected per datasheet; SDADC disabled",
            "NPOR held low before power and until supplies stable; release high impedance; pins LQFP48=20, LQFP64=28, LQFP100=37, UFBGA100=L6, WLCSP66=G2",
            "No low-power entry or unrelated peripheral activity; obey RCC peripheral enable delay if enabling peripherals",
            "No installed runtime enforcement or physical programming claim"
        ]
    },
    "STM32F328": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f328c8-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-64k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1001"
        ],
        "pin_routes": {
            "LQFP/48": [
                "34",
                "37"
            ]
        },
        "source_ids": [
            "rm0316",
            "ds_f328",
            "errata_10"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 1.656-1.944 V, VDDA 1.65-3.6 V and >= VDD, apply VDDA first; NPOR held low before VDDA until VDD stable, then release to high impedance; SWD I/O matches VDD; no external VPP",
            "12 KiB work area within 12 KiB main SRAM; no CCM or enlargement; exclusive halted loader",
            "ES0260 section 2.1.4: no DMA access to Flash; halt/reset user code, no concurrent CPU/DMA Flash access",
            "NPOR pin 20 for LQFP48; no CCM access",
            "No installed runtime enforcement or physical programming claim"
        ]
    },
    "STM32F358": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f358xc-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-256k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1001",
            "0x1003"
        ],
        "pin_routes": {
            "LQFP/48": [
                "34",
                "37"
            ],
            "LQFP/64": [
                "46",
                "49"
            ],
            "LQFP/100": [
                "72",
                "76"
            ]
        },
        "source_ids": [
            "rm0316",
            "ds_f358",
            "errata_04"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 1.656-1.944 V, VDDA 1.65-3.6 V and >= VDD, apply VDDA first; NPOR held low before VDDA until VDD stable, then release to high impedance; SWD I/O matches VDD; no external VPP",
            "12 KiB work area within 40 KiB main SRAM; no CCM or enlargement; exclusive halted loader",
            "ES0232 section 2.2.2: revision Z loader and buffer stay within first 12 KiB of main SRAM; no CCM or work-area enlargement",
            "NPOR pins LQFP48=20, LQFP64=28, LQFP100=37",
            "No installed runtime enforcement or physical programming claim"
        ]
    },
    "STM32F398": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f398ve-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-512k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1003"
        ],
        "pin_routes": {
            "LQFP/100": [
                "72",
                "76"
            ]
        },
        "source_ids": [
            "rm0316",
            "ds_f398",
            "errata_13"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 1.656-1.944 V, VDDA 1.65-3.6 V and >= VDD, apply VDDA first; NPOR held low before VDDA until VDD stable, then release to high impedance; SWD I/O matches VDD; no external VPP",
            "12 KiB work area within 64 KiB main SRAM; no CCM or enlargement; exclusive halted loader",
            "ES0297 section 2.1.2: CPU clock >=100 kHz and prefetch always on during qualified operations; pinned reset-init enables PRFTBE and 64 MHz; reject incompatible reset/clock paths",
            "NPOR pin 37 for LQFP100; no CCM access",
            "No installed runtime enforcement or physical programming claim"
        ]
    },
    "STM32F302_high": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f302xde-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-384k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-512k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1003"
        ],
        "pin_routes": {
            "LQFP/64": [
                "46",
                "49"
            ],
            "LQFP/100": [
                "72",
                "76"
            ],
            "LQFP/144": [
                "105",
                "109"
            ],
            "UFBGA/100": [
                "A11",
                "A10"
            ]
        },
        "source_ids": [
            "rm0365",
            "ds_f302_high",
            "errata_12"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 2.4–3.6 V is a conservative qualification subset of the datasheet range, VDDA >= VDD; target clock and flash wait states valid",
            "12 KiB work area within 64 KiB main SRAM; no work-area enlargement; halted exclusive loader scope",
            "ES0284: CPU clock >= 100 kHz and prefetch buffer always enabled during qualified operations; pinned CFG reset-init enables PRFTBE and 64 MHz clock; reject incompatible reset/clock paths",
            "UFBGA100 A11/A10 is not the WLCSP100 E3/C2 route; no installed runtime enforcement claim"
        ]
    },
    "STM32F303_low": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f303x6x8-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-32k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-64k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1001"
        ],
        "pin_routes": {
            "LQFP/32": [
                "23",
                "24"
            ],
            "LQFP/48": [
                "34",
                "37"
            ],
            "LQFP/64": [
                "46",
                "49"
            ],
            "WLCSP/49": [
                "C2",
                "A1"
            ]
        },
        "source_ids": [
            "rm0316",
            "ds_f303_low",
            "errata_06"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 2.4–3.6 V is a conservative qualification subset of the datasheet range, VDDA >= VDD; target clock and flash wait states valid",
            "12 KiB work area within 12 KiB main SRAM; no CCM or work-area enlargement; halted exclusive loader scope",
            "No installed runtime enforcement claim"
        ]
    },
    "STM32F303_high": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f303xde-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-384k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-512k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1003"
        ],
        "pin_routes": {
            "LQFP/64": [
                "46",
                "49"
            ],
            "LQFP/100": [
                "72",
                "76"
            ],
            "LQFP/144": [
                "105",
                "109"
            ],
            "UFBGA/100": [
                "A11",
                "A10"
            ],
            "WLCSP/100": [
                "E3",
                "C2"
            ]
        },
        "source_ids": [
            "rm0316",
            "ds_f303_high",
            "errata_11"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 2.4–3.6 V is a conservative qualification subset of the datasheet range, VDDA >= VDD; target clock and flash wait states valid",
            "12 KiB work area within 64 KiB main SRAM; no CCM or work-area enlargement; halted exclusive loader scope",
            "ES0261: CPU clock >= 100 kHz and prefetch buffer always enabled during qualified operations; pinned CFG reset-init enables PRFTBE and 64 MHz clock; reject incompatible reset/clock paths",
            "No installed runtime enforcement claim"
        ]
    },
    "STM32F373": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f373xx-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-64k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-128k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-256k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x2000"
        ],
        "pin_routes": {
            "LQFP/48": [
                "34",
                "37"
            ],
            "LQFP/64": [
                "46",
                "49"
            ],
            "LQFP/100": [
                "72",
                "76"
            ],
            "UFBGA/100": [
                "A11",
                "A10"
            ]
        },
        "source_ids": [
            "rm0313",
            "ds_f373",
            "errata_00"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 2.4–3.6 V is a conservative qualification subset of the datasheet range, VDDA >= VDD; target clock and flash wait states valid",
            "12 KiB work area fits minimum 16 KiB main SRAM; no low-power entry or unrelated peripheral activity; ES0189 RCC peripheral-enable delay applies if peripherals are enabled",
            "UFBGA100 available for 64/128/256 KiB per ST September 2026 Table 2 correction; no installed runtime enforcement claim"
        ],
        "supplemental_source": {
            "source_id": "st_f373_docid022691_table2_correction_202609",
            "url": "https://community.st.com/stm32-mcus-60/stm32-mcu-datasheets-expected-preliminary-updates-127810",
            "reviewed_on": "2026-12-03",
            "update_date": "2026-09",
            "scope": "DocID022691 Rev 7 Table 2; UFBGA100 64/128/256 KiB",
            "integrity": "not_content_pinned"
        }
    },
    "STM32F302_low": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f302x6x8-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-32k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-64k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1001"
        ],
        "pin_routes": {
            "UFQFPN/32": [
                "23",
                "24"
            ],
            "LQFP/48": [
                "34",
                "37"
            ],
            "LQFP/64": [
                "46",
                "49"
            ],
            "WLCSP/49": [
                "B3",
                "A1"
            ]
        },
        "source_ids": [
            "rm0365",
            "ds_f302_low",
            "errata_07"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 2.4–3.6 V is a conservative qualification subset of the datasheet range, VDDA >= VDD; target clock and flash wait states valid",
            "12 KiB work area within 16 KiB SRAM; no claim of installed runtime enforcement"
        ]
    },
    "STM32F301": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f301x6x8-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-32k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-64k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1001"
        ],
        "pin_routes": {
            "LQFP/32": [
                "23",
                "24"
            ],
            "UFQFPN/32": [
                "23",
                "24"
            ],
            "LQFP/48": [
                "34",
                "37"
            ],
            "LQFP/64": [
                "46",
                "49"
            ],
            "WLCSP/49": [
                "B3",
                "A1"
            ]
        },
        "source_ids": [
            "rm0366",
            "ds_f301",
            "errata_05"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 2.4–3.6 V is a conservative qualification subset of the datasheet range, VDDA >= VDD; target clock and flash wait states valid",
            "12 KiB work area within 16 KiB SRAM; no claim of installed runtime enforcement"
        ]
    },
    "STM32F302_mid": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f302xbc-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-128k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-256k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1001",
            "0x1003"
        ],
        "pin_routes": {
            "LQFP/48": [
                "34",
                "37"
            ],
            "LQFP/64": [
                "46",
                "49"
            ],
            "LQFP/100": [
                "72",
                "76"
            ],
            "WLCSP/100": [
                "E3",
                "C2"
            ]
        },
        "source_ids": [
            "rm0365",
            "ds_f302_mid",
            "errata_03"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 2.4–3.6 V is a conservative qualification subset of the datasheet range, VDDA >= VDD; target clock and flash wait states valid",
            "OpenOCD loader and data confined to first 12 KiB of main SRAM; no CCM or work-area override (ES0231/ES0204 section 2.2.2; revision Z 16 KiB address-offset hazard; Y fixed); no installed runtime enforcement claim"
        ]
    },
    "STM32F303_mid": {
        "programming_profile_path": "data/ic-support/profiles/programming/stm32f3-f303xbc-flash-v1.json",
        "geometry_paths": [
            "data/ic-support/profiles/memory-geometry/stm32f3-128k-2kpage-v1.json",
            "data/ic-support/profiles/memory-geometry/stm32f3-256k-2kpage-v1.json"
        ],
        "reviewed_rev_ids": [
            "0x1001",
            "0x1003"
        ],
        "pin_routes": {
            "LQFP/48": [
                "34",
                "37"
            ],
            "LQFP/64": [
                "46",
                "49"
            ],
            "LQFP/100": [
                "72",
                "76"
            ],
            "WLCSP/100": [
                "E3",
                "C2"
            ]
        },
        "source_ids": [
            "rm0316",
            "ds_f303_mid",
            "errata_01"
        ],
        "runtime_limits": [
            "Exact capacity and DEV_ID/REV_ID required; no driver fallback or override authority",
            "Halted main-Flash operations only; no whole-bank erase because pinned driver selects mass erase",
            "RDP0 and WRP unprotected required; no option mutation or unlock",
            "SWD only; VDD 2.4–3.6 V is a conservative qualification subset of the datasheet range, VDDA >= VDD; target clock and flash wait states valid",
            "OpenOCD loader and data confined to first 12 KiB of main SRAM; no CCM or work-area override (ES0231/ES0204 section 2.2.2; revision Z 16 KiB address-offset hazard; Y fixed); no installed runtime enforcement claim"
        ]
    }
}
BLOCKED = ["mass_erase", "full_bank_erase", "readout_unlock", "option_erase",
           "option_write", "security_mutation", "otp_program"]


class QualificationError(ValueError):
    """Invalid or incomplete source evidence."""


def require(condition, reason):
    if not condition:
        raise QualificationError("STM32F3 qualification: " + reason)


def load(root, path):
    return json.loads((root / path).read_text(encoding="utf-8"))


def blob_sha(payload):
    return hashlib.sha1(b"blob " + str(len(payload)).encode("ascii") + b"\0" + payload).hexdigest()


def geometry(size):
    require(type(size) is int and size in {k * 1024 for k in SIZES}, "unsupported exact capacity")
    return {"main_flash_start": "0x08000000", "main_flash_size_bytes": size,
            "page_count": size // 2048, "erase_unit": "page", "erase_unit_bytes": 2048,
            "program_unit": "halfword", "program_unit_bytes": 2}


class Stm32F3QualificationProvider:
    """Validate exact reviewed source evidence; retain remaining candidates as L1."""

    def __init__(self, root: Path, catalog=None):
        packet, lock = load(root, PACKET), load(root, LOCK)
        require(packet["status"] == "research_only_not_admission"
                and lock["status"] == "reviewed_source_only"
                and lock["source_lock_id"] == "plasma-openocd-stm32f3-5088-draft-v1",
                "research/admission boundary")
        require(lock["candidate_packet"] == {"path": PACKET,
                "git_blob_sha1": blob_sha((root / PACKET).read_bytes())}, "candidate packet blob drift")
        require(lock["provider"]["target_config"] == CFG
                and lock["provider"]["flash_driver"] == "stm32f1x"
                and lock["provider"]["source_commit"] == "5088db4c9154ca833c6d558381074b33672e127a",
                "pinned provider identity")
        engine = load(root, "release/plasma-openocd-engine.json")["upstream"]
        artifact = load(root, "release/plasma-openocd-engine-artifacts.json")["artifacts"]["x86_64"]
        require(engine["commit"] == lock["provider"]["source_commit"]
                and engine["version"] == lock["provider"]["version"]
                and artifact["engine_id"] == lock["provider"]["engine_id_x86_64"]
                and artifact["artifact_sha256"] == lock["provider"]["artifact_sha256_x86_64"],
                "engine or artifact drift")
        require(lock["provider_files"] == {
            "target_config": {"git_blob_sha1": "e616c20f89655a654d1ed44905c3f3a492d74c8d",
                              "sha256": "55ea3f22a6b3d61f6dc2d773637972542e415751a5f6a9e0928d85d186708aef"},
            "flash_driver": {"git_blob_sha1": "f512a26e9c6607ec1e1485908723d6dfd570dedc",
                             "sha256": "358ace3e33f3859c89e89192be56af7f89c7bba01f34d0944eb5af6b016b6626"}},
                "reviewed upstream file identity drift")
        docs = packet["official_documents"]
        require(len(docs) == 34 and lock["official_document_sha256"] ==
                {name: doc["sha256"] for name, doc in docs.items()}, "PDF receipt lock")
        for doc in docs.values():
            require(bool(re.fullmatch("[0-9a-f]{64}", doc["sha256"]))
                    and doc["url"].startswith("https://www.st.com/resource/en/")
                    and doc["byte_length"] > 0 and bool(doc["cover_revision"]), "PDF receipt")
        with (root / CATALOG).open(newline="", encoding="utf-8") as fh:
            raw = list(csv.DictReader(fh))
        inventory = {r["icpn"]: r for r in raw}
        records = packet["records"]
        require(len(raw) == len(inventory) == len(records) == 192
                and {r["icpn"] for r in records} == set(inventory)
                and len({r["base_device"] for r in records}) == 69
                and Counter(r["batch"] for r in records) == BATCHES
                and Counter(r["device_id"] for r in records) == IDS, "exact inventory/count drift")
        profiles = lock["programming_candidates"]
        require(set(profiles) == set(packet["cohorts"]) and len(profiles) == 14, "cohort set")
        expected_geometry = [{"flash_size_bytes": k * 1024, "page_size_bytes": 2048,
                              "page_count": k // 2} for k in SIZES]
        require(packet["geometry_candidates"] == lock["geometry_candidates"] == expected_geometry,
                "geometry candidate drift")
        for r in records:
            item = inventory[r["icpn"]]
            profile = profiles[r["cohort"]]
            cohort = packet["cohorts"][r["cohort"]]
            g = geometry(r["flash_size_bytes"])
            require(item["manufacturer"] == VENDOR and item["base_device"] == r["base_device"]
                    and item["package"] + "/" + item["pin_count"] == r["package"]
                    and item["flash_size"] == str(g["main_flash_size_bytes"] // 1024) + " KiB"
                    and item["openocd_target_config"] == CFG and r["qualification"] == "L1",
                    "canonical exact identity drift: " + r["icpn"])
            require(profile["status"] == "review_pending"
                    and profile["reference_manual"] == r["reference_manual"]
                    and profile["datasheet"] == cohort["datasheet"]
                    and profile["errata"] == cohort["errata"]
                    and all(profile[k] in docs for k in ("reference_manual", "datasheet", "errata"))
                    and profile["device_id"] == r["device_id"]
                    and r["flash_size_bytes"] in profile["supported_flash_sizes_bytes_candidate"]
                    and profile["page_size_bytes_candidate"] == 2048
                    and profile["program_unit_bytes_candidate"] == 2
                    and profile["low_voltage"] == (r["batch"] == "F3-B4"),
                    "cohort/profile mismatch: " + r["icpn"])
        reviewed = [r for r in records if r["cohort"] in REVIEWED_COHORTS]
        require(Counter(r["cohort"] for r in reviewed) == REVIEWED_COHORTS
                and lock["reviewed_exact_keys"] == [[VENDOR, r["icpn"]] for r in reviewed]
                and set(lock["reviewed_cohorts"]) == set(REVIEWED_COHORTS)
                and lock["reviewed_profiles"] == REVIEWED_PROFILE_BLOBS,
                "reviewed exact cohort or profile set drift")
        supplemental_review = {
            "um1786": {
                "source_id": "st_um1786_rev8_f3",
                "url": "https://www.st.com/resource/en/user_manual/um1786-description-of-stm32f3-hal-and-lowlayer-drivers-stmicroelectronics.pdf",
                "locator": "UM1786 Rev 8, p.1136, LL_DBGMCU_GetDeviceID / LL_DBGMCU_GetRevisionID",
                "facts": {
                    "STM32F318": "0x439",
                    "STM32F378": "0x432",
                    "STM32F334": "0x438",
                    "numeric_revision_mapping": "not provided"
                },
                "reviewed_on": "2026-12-04",
                "integrity": "reviewed_facts_only_raw_bytes_not_attested"
            },
            "f373_correction": {
                "source_id": "st_f373_docid022691_table2_correction_202609",
                "url": "https://community.st.com/stm32-mcus-60/stm32-mcu-datasheets-expected-preliminary-updates-127810",
                "locator": "September 2026, DocID022691 Rev 7, Table 2",
                "facts": {
                    "package": "UFBGA/100",
                    "supported_flash_kib": [
                        64,
                        128,
                        256
                    ],
                    "supersedes": "256 KiB-only footnote",
                    "affected_exact_icpns": [
                        "STM32F373V8H6",
                        "STM32F373VBH6"
                    ]
                },
                "reviewed_on": "2026-12-04",
                "integrity": "reviewed_facts_only_raw_bytes_not_attested"
            },
            "f334_pcn": {
                "source_id": "st_pcn12405_f3",
                "url": "https://www.mouser.com/PCN/STMicroelectronics_MDG_21_12405.pdf",
                "locator": "ST MDG/21/12405 public products list (PDF p.4); MDG-MCD-RER1802 printed pp.5,9-10",
                "facts": {
                    "die": "438",
                    "product_groups": [
                        "STM32F30x",
                        "STM32F32x",
                        "STM32F33x"
                    ],
                    "test_vehicle_die": "F438CCC1 Cut 1.1",
                    "test_vehicle_products": [
                        "STM32F334R8T7",
                        "STM32F334R8T6"
                    ],
                    "covered_exact_icpns": [
                        "STM32F334C4T6",
                        "STM32F334C6T6",
                        "STM32F334C6T6TR",
                        "STM32F334C6T7",
                        "STM32F334C6T7TR",
                        "STM32F334C8T6",
                        "STM32F334C8T6TR",
                        "STM32F334C8T7",
                        "STM32F334C8T7TR",
                        "STM32F334C8Y6TR",
                        "STM32F334C8Y7TR",
                        "STM32F334K4T6",
                        "STM32F334K6T6",
                        "STM32F334K6T7",
                        "STM32F334K8T6",
                        "STM32F334K8T6TR",
                        "STM32F334K8T7",
                        "STM32F334K8U6",
                        "STM32F334K8U6TR",
                        "STM32F334R6T6",
                        "STM32F334R8T6",
                        "STM32F334R8T6TR",
                        "STM32F334R8T7",
                        "STM32F334R8T7TR"
                    ],
                    "corroborated_numeric_revision": "0x1001",
                    "revision_mapping_basis": "Same-die manufacturer PCN plus RM0316 Rev 10 p.1102 Rev Z and ES0258 Rev 8 Table 1; not direct F334 numeric mapping"
                },
                "reviewed_on": "2026-12-04",
                "integrity": "reviewed_facts_only_raw_bytes_not_attested"
            }
        }
        require(lock.get("supplemental_review") == supplemental_review,
                "supplemental manufacturer review facts drift")
        require(lock.get("blocked_cohorts") == {} and
                lock["reviewed_cohorts"]["STM32F334"]["reviewed_rev_ids"] == ["0x1001"],
                "F334 bounded same-die revision evidence boundary")
        require(all(docs[k]["sha256"] == digest for k, digest in REVIEWED_DOC_HASHES.items()),
                "reviewed PDF source drift")
        loaded = {}
        for path, digest in REVIEWED_PROFILE_BLOBS.items():
            require(blob_sha((root / path).read_bytes()) == digest, "profile blob drift: " + path)
            value = load(root, path)
            require(value["status"] == "reviewed_source_only"
                    and value["provider_source_lock_id"] == lock["source_lock_id"]
                    and value["evidence"], "profile provenance drift")
            loaded[path] = value
        programming_by_cohort = {}
        for cohort, expected in REVIEWED_COHORT_EVIDENCE.items():
            group = lock["reviewed_cohorts"][cohort]
            candidate = profiles[cohort]
            cohort_records = [r for r in reviewed if r["cohort"] == cohort]
            require(all(group[key] == value for key, value in expected.items())
                    and group["pin_routes"] == candidate["pin_routes_candidate"]
                    and group["reviewed_rev_ids"] == candidate["revision_ids_observed"]
                    and group["source_ids"] == [candidate[k] for k in ("reference_manual", "datasheet", "errata")],
                    "reviewed route/revision evidence drift: " + cohort)
            programming = loaded[group["programming_profile_path"]]
            data = programming["data"]
            sizes = sorted({r["flash_size_bytes"] for r in cohort_records})
            low_voltage = candidate["low_voltage"]
            electrical = data["electrical"]
            expected_vdd = {"min": 1.656, "max": 1.944} if low_voltage else {"min": 2.4, "max": 3.6}
            require(programming["kind"] == "programming"
                    and programming["scope"]["base_devices"] == list(dict.fromkeys(r["base_device"] for r in cohort_records))
                    and programming["scope"]["exact_device_id"] == candidate["device_id"]
                    and data["expected_device_id"] == candidate["device_id"]
                    and data["reviewed_rev_ids"] == group["reviewed_rev_ids"]
                    and data["device_id_register"] == "0xE0042000"
                    and data["flash_size_register"] == "0x1FFFF7CC"
                    and data["supported_flash_sizes_bytes"] == sizes
                    and group["geometry_paths"] == [GEOMETRY_PROFILES[size // 1024] for size in sizes]
                    and data["page_size_bytes"] == 2048
                    and data["program_granularity_bytes"] == 2
                    and data["flash_size_read_fail_closed"] is True
                    and data["user_flash_size_override_as_authority"] is False
                    and data["required_protection"] == {"rdp_level": 0, "wrp_unprotected": True}
                    and electrical["vdd_programming_v"] == expected_vdd
                    and electrical["vdda_must_be_at_least_vdd"] is True
                    and electrical["swd_io_supply"] == "VDD"
                    and electrical["swd_probe_level_must_match_supply"] is True
                    and electrical["external_vpp_required"] is False
                    and electrical.get("npor_hold_low_until_vdd_stable", False) is low_voltage
                    and (not low_voltage or electrical["swd_io_supply_v"] == expected_vdd)
                    and data["work_area"]["start"] == "0x20000000"
                    and data["work_area"]["size_bytes"] == 12288
                    and data["work_area"]["available_sram_bytes"] >= data["work_area"]["size_bytes"]
                    and data["required_operations"] == list(OPERATIONS)
                    and data["disallowed_operations"] == BLOCKED,
                    "programming profile semantics: " + cohort)
            programming_by_cohort[cohort] = programming
        for size, path in GEOMETRY_PROFILES.items():
            g = loaded[path]["data"]
            require(loaded[path]["kind"] == "memory_geometry"
                    and g["main_flash_size_bytes"] == size * 1024
                    and g["page_size_bytes"] == 2048 and g["page_count"] == size // 2
                    and g["program_granularity_bytes"] == 2
                    and int(g["main_flash_end"], 16) == 0x08000000 + size * 1024 - 1,
                    "geometry profile semantics")
        for r in reviewed:
            group = REVIEWED_COHORT_EVIDENCE[r["cohort"]]
            programming = programming_by_cohort[r["cohort"]]
            require(r["package"] in group["pin_routes"]
                    and r["base_device"] in programming["scope"]["base_devices"],
                    "reviewed package or base mismatch")
            if catalog is not None:
                row = catalog.resolve(VENDOR, r["icpn"])
                require(row is not None and row.production_admitted
                        and row.identity_state == "IDENTIFIED" and row.mapping_status == "mapped"
                        and row.target_config == CFG and row.base_device == r["base_device"]
                        and row.package + "/" + str(row.pin_count) == r["package"]
                        and row.flash_size == str(r["flash_size_bytes"] // 1024) + " KiB",
                        "production exact identity mismatch: " + r["icpn"])
        self._records = {r["icpn"]: r for r in records}
        self._reviewed = {r["icpn"]: r for r in reviewed}
        self._profiles = profiles
        self._programming = programming_by_cohort
        self._geometry = {size: loaded[path] for size, path in GEOMETRY_PROFILES.items()}
        self._provider = lock["provider"]
        self._limits = {cohort: group["runtime_limits"] for cohort, group in REVIEWED_COHORT_EVIDENCE.items()}

    @property
    def reviewed_exact_keys(self):
        return tuple((VENDOR, key) for key in self._reviewed)

    def lookup(self, manufacturer, exact_icpn):
        return self.describe(manufacturer, exact_icpn) if manufacturer == VENDOR and exact_icpn in self._reviewed else None

    def describe(self, manufacturer, exact_icpn):
        if manufacturer != VENDOR or exact_icpn not in self._records:
            return {"software_state": "UNKNOWN", "reviewed": False}
        if exact_icpn in self._reviewed:
            entry = self._reviewed[exact_icpn]
            size = entry["flash_size_bytes"]
            cohort = entry["cohort"]
            programming = self._programming[cohort]
            return {"schema_version": "1.0.0", "registry_id": "plasma-openocd-stm32f3-5088-v1",
                    "software_state": "SUPPORTED", "reviewed": True,
                    "provider": {"provider_id": self._provider["provider_id"],
                                 "version": self._provider["version"],
                                 "source_commit": self._provider["source_commit"],
                                 "runtime_id": self._provider["engine_id_x86_64"],
                                 "target_config": CFG, "flash_driver": "stm32f1x"},
                    "operations": {op: {"state": "SUPPORTED", "scope": "host_only_source_review"} for op in OPERATIONS},
                    "programming": {"programming_profile_id": programming["profile_id"],
                                    "memory_geometry_profile_id": self._geometry[size // 1024]["profile_id"],
                                    "debug_transport": ["SWD"],
                                    "electrical": {k: deepcopy(v) for k, v in programming["data"]["electrical"].items()
                                                   if k != "vdda_must_be_at_least_vdd"},
                                    "flash_geometry": geometry(size),
                                    "blocked_operations": list(BLOCKED),
                                    "backend_constraints": list(self._limits[cohort])},
                    "installed_runtime_attested": False, "hardware_runtime_ready": False,
                    "physical_programming_qualified": False}
        return {"software_state": "CANDIDATE", "reviewed": False,
                "operations": {}, "programming": None,
                "installed_runtime_attested": False,
                "hardware_runtime_ready": False,
                "physical_programming_qualified": False}

    def candidate_evidence(self, manufacturer, exact_icpn):
        """Diagnostic only: never consumed by the production registry."""
        if manufacturer != VENDOR or exact_icpn not in self._records:
            return None
        record = self._records[exact_icpn]
        profile = self._profiles[record["cohort"]]
        return {"record": deepcopy(record), "programming_candidate": deepcopy(profile),
                "pin_route_candidate": deepcopy(profile["pin_routes_candidate"].get(record["package"])),
                "geometry_candidate": geometry(record["flash_size_bytes"]),
                "admission": ("REVIEWED_SOURCE_ONLY" if exact_icpn in self._reviewed
                              else "BLOCKED_PENDING_TECHNICAL_REVIEW")}


def get_default_stm32f3_qualification_provider():
    from plasma_web.device_catalog import DeviceCatalogIntegrityError, get_default_device_catalog
    from plasma_web.runtime_evidence_root import default_runtime_evidence_root, source_files_available

    root = default_runtime_evidence_root()
    files = (PACKET, LOCK, CATALOG, *REVIEWED_PROFILE_BLOBS)
    if not source_files_available(root, files):
        return None
    try:
        return Stm32F3QualificationProvider(root, get_default_device_catalog())
    except (QualificationError, OSError, KeyError, TypeError, ValueError) as exc:
        raise DeviceCatalogIntegrityError(str(exc)) from exc
