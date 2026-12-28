# Phase 2 manual hardware qualification plan (F10-F13): NOT RUN

A person must be at the bench for every run. Nothing here is approved for unattended use. Release `7f5b10c30`, both Sites, Bundle B unless noted.

SAFE_OFF proves only that the PPU stopped driving SWD. It does not prove that the DUT has no power. Before touching a DUT or a wire, measure VTref and the DUT supply.

## Before the first run
1. Close F08: look at the DUTs of Site 1 and Site 2, then acknowledge the unknown results in the Console. A script must not do this.
2. One ordinary two-Site Batch passes.
3. Record boot ID, ext4 error count, open Receipts, SD use, active FPGA image.
4. Confirm how power is cut (switch or relay on the 12 V input, or the USB supply) and that the DUT supply is separate or shared. Write it down: it decides what F12 does to the DUT.
5. Connect the scope or logic analyser to SWDIO, SWCLK, nRST and VTref of both Sites.

## Runs
| ID | Runs | Action | Expected |
|---|---:|---|---|
| F10 | 3 | `reboot` while idle | New boot ID; Golden image loaded and recorded before any Job is accepted; PPU rejoins; next Batch loads Image B and passes; no manual unlock |
| F11 | 3 | `reboot` in Erase, Program, Verify (one each) | Interrupted Jobs are never PASS; no resend; no manual unlock; next Batch passes |
| F12 | 3 | Cut power in Erase, Program, Verify (one each), wait 10 s, restore | As F11; ext4 error count stays 0; no Receipt damaged; permanent record in the Controller complete |
| F13 | 3 | Cut power during an FPGA load (switch from Bundle B to a Bundle with image A) | PPU does not stay in RECOVERY; Golden is proven before the next load; correct FPGA identity; next Batch passes |

F12 and F13 are 3 runs each because each power cut can damage the SD card. Stop after the first ext4 error.

## Record per run
Time of the action, boot ID before and after, first Golden load in the kernel log, Job / Batch / Reservation outcome, time to IDLE, seals, Receipts, SD writes before and after, screenshots of the four signals from reset until the Golden load and until the Job image load.

The signal levels between reset and the Golden load have never been measured. This is the most important open question of Phase 2.

## Stop
Unexpected drive or clock on SWD, a Job accepted before Golden is proven, wrong FPGA identity, PASS of an interrupted Job, ext4 error, PPU not back after 10 minutes, any heat or smell.

## Then
Remaining F08 repetitions (3). Each leaves one unknown result, so acknowledge after each. After that Phase 3: 100 two-Site Batches without faults.
