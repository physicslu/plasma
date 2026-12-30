# L3 of STM32F103C8T6 with the SWD WAIT repair (2026-12-30)

One Batch on the PYNQ-Z2 with the formal Release, added to the L3 records of the IC. The older L3 record is unchanged.

| Item | Value |
|---|---|
| Batch | `d8111b3f0fa9e7e1e2736042f537b8a3`: erase, program, verify, Sites 1 and 2, 2 MHz, official Route |
| Result | PASS on both Sites, one submission, no Retry, SAFE_OFF VERIFIED, Receipt acknowledged |
| Data | 65,536 bytes; readback SHA-256 equals the image (`b81221e6db8b3e62e322ee303026b357e7d758978a1958d020af4bcf54e29722`) |
| PPU Release | `0.2.1-a31935fc5b07` (built from main) |
| Controller | `8cb3d444a7a1` (main) |
| OpenOCD Engine | `0.12.0+dev-5088db4c9154-1699c7d9214fcc33` |
| FPGA Image | `z2-swd-opp-v1-dc7f53b9d82c`, BIN SHA-256 `51aadf357ed8a449742f2cf411b22802c31b225bebf86123da74d6f2e1ffcfab` |

## Conditions of the Owner for the FPGA evidence

| Condition | Evidence |
|---|---|
| Loaded Image SHA-256 known | `fpga-state.json`, before and after |
| Same Image and PPU Boot ID before and after | equal in both captures |
| No activation, reload or restart during the Batch | same deployment transaction before and after; the Batch activated nothing |
| Batch, Job, Receipt and Engine agree | `program-batch.json`, `manager-run-site1.json`, `manager-run-site2.json`, `engine-selection-verify.json` |
| One session used the PPU | statement of this report; it cannot be proved by code |

The Batch before this one switched the Programming Resource to 2 MHz with another firmware file. This Batch reused it, so its Receipt names the Bundle that was active (`dc00dae6…`). The Programming Resource and the firmware file are proved by their own SHA-256 in the Receipt.

`engine-selection-verify.json` was read 13 minutes after the Batch, with the same Release installed and no Batch or deployment in between.

## Not covered

- FPGA Image `z2-independent-swd-v5-cdf8fda6bf03`: L3 NOT TESTED (Owner decision).
- 5 MHz was tested with a customer Route and is not part of this L3 record.
- Socket, Adapter and electrical measurements.
