# 計畫鎖定後的變更（第 2 階段開始前）

- **版本：** 71db37dfc 無法安裝到有大量 Receipt 的 Z2（#1996），且 F08 後無法更新 Controller（#1998）。Owner 核准兩項修正；兩端固定版本改為 eebe0d77e（含 #1995、#1997、#1999）。
- **UNKNOWN 確認：** F08-01、F08-02 由 Owner 查看 DUT 後，授權 Session 代為記錄（ack/f08-01-02.txt）。
- **工具：** `h/fi.py`、`h/snap.sh`、`hb/*` 改指向新版工作目錄；`hb/go.sh` 路徑修正；`hb/gate.py` 不再把 `.diag-`（已 ACK 的失敗診斷檔）當成未結案 Receipt。
- **沒有變更：** 情境、注入方式、預期結果、停止條件、`scenarios.json`。
- **第 3 階段後：** `OWNER-STEPS.md` 更新待確認的 Run；最終 100 批的「前一個 Bundle」為 B（不是 C），執行前再讀回確認一次。
- **UNKNOWN 確認：** F08-03、F08-04 由 Owner 確認 DUT 並授權 Session 代為記錄（ack/f08-03-04.txt）。

- F08-05 (Run d57097407a22e9968ad037a56d7bab15, Site 1): acknowledged on 2026-12-28 at 12:35 by the session, on the Owner's explicit authorization after looking at the DUT (ack/f08-05.txt). The result stays OUTCOME_UNKNOWN. Phase 3 is complete.

- h/manual.py: the first try of F10-01 ended at the prompt because "ok" was typed in full-width letters. Nothing was sent or restarted. The prompt now accepts full-width letters too (NFKC); no other rule changed.

- F10-01, 2026-12-28 12:37: the restart worked, but h/manual.py ended with STOP ("Golden was the first FPGA load": false). Tool error, not a product error: the tool read the kernel log about 98 s after the start, and the board loaded Golden (`base.bin`) at 132.9 s. The boot before that loaded it at 165.2 s. manual.py now waits up to 4 minutes for the first FPGA load; the rule itself is unchanged. The missing ordinary Batch was sent by h/finish_f10_01.py. Kept: runs/F10-01/record-first.json, runs/F10-01/manual-as-run.py.
- Observation: the PPU reports IDLE about 42 s before Golden is loaded. The contract (web-rest-api-contract.md, #1956) says Root refuses every Site and every other image until then. A Job sent inside this gap is NOT TESTED.

- F10-01 to F10-03 all passed on 2026-12-28 (IDLE 104.4 to 106.2 s after contact was lost).

- F11-01 was run by the Owner with h/manual.py. F11-02 and F11-03 are run by the session with h/auto.py, on the Owner's authorization (2026-12-28), with the stored Z2 login after each restart. The DUT check and the authorization of every UNKNOWN stay with the Owner (h/ack_owner.sh keeps the words in ack/).

- 2026-12-28 13:01, Owner's words: 「可以不用確認Site 1 和 Site 2 的 DUT，都沒有改變。」 From here on, for F11-03, the session records the UNKNOWNs without asking for a new look at the DUTs. This was an Owner decision; the report has to say that F11-03 was acknowledged without a DUT check after the interruption. It is not applied to the power cuts (F12, F13).

- Phase 5 bench facts from the Owner (2026-12-28): the Z2 is powered over USB; the DUTs share the supply of the Z2, so a power cut also removes the power of both DUTs; no oscilloscope or logic analyser. All electrical items (SWD, nRST and VTref levels at power loss) are NOT TESTED.

- Correction by the Owner (2026-12-28): the DUTs do NOT share the supply of the Z2. A power cut of the Z2 leaves both DUTs powered, with their SWD, nRST and VTref wires on an unpowered Z2. This replaces the line above about a shared supply. Everything electrical stays NOT TESTED.

- Owner's decisions for phase 5 (2026-12-28): 「DUT 與 Z2 一起切斷，不備份 SD 卡」. Both supplies are cut together, so "only the Z2 loses power while the DUT stays powered" is NOT TESTED. No image of the SD card was made; the session had pointed out that two cards were damaged in this Z2 before.

- Phase 4 complete on 2026-12-28 at 13:04: F10-01..03 and F11-01..03 passed. The session then shut the Z2 down in the ordinary way, for the re-cabling of the supplies by the Owner.

- 2026-12-28 13:12, power supply as seen by the USB log of the CONTROLLER_HOST: the Z2 (its FTDI port), both DUT boards and one more device sit on one USB hub, connected to the CONTROLLER_HOST, since 2026-12-25 00:03. At 13:07:48 only that fourth device was unplugged; the hub, the Z2 and both DUT boards have not lost their USB connection. So the supplies were already shared through this hub during phases 1 to 4, and the Z2, which was shut down at 13:06, has not started again. The USB log also gives an independent time for every later power cut.

- Phase 5 method (Owner, 2026-12-28): the hub has its own adapter. The Owner pulls the adapter and the USB cable to the CONTROLLER_HOST together, within one second. The USB log and the Ethernet carrier log of the CONTROLLER_HOST give the time; the exact order inside that second is not known.

- F12-01 (2026-12-28 13:17) aimed at erase and hit the program stage of both Sites: the Owner cut the power 2.0 s (USB log) to 2.9 s (Ethernet link) after the signal, and erase lasts only 1.45 s. It counts as the program case. F12-02 now aims at erase, F12-03 at verify, and the signal comes earlier by the measured reaction time. The pass criteria are unchanged. Timing source: the Z2 clock in events.jsonl was 779 s behind the CONTROLLER_HOST.

- F12-02 (13:22): last recorded stage was program (just started) at Site 1 and erase at Site 2. It counts as the erase case.

- F12-03 (13:27): both Sites were cut in the verify stage. F12-01 to F12-03 cover program, erase and verify; all passed. Before the last Batch of F12-03 both DUTs reported firmware version 0.2 over USB (read only).

- F13 signal times changed from 0, 4, 8 s to 0, 7, 11 s after the switch was sent. Measured in recable-1: the kernel starts to write the image 9.3 s after the submit and the switch is verified after 16.9 s; the power is gone 2 to 3 s after the signal. So the three cuts aim before, at and after the write. The pass criteria are unchanged.

- First try of F13-01 (2026-12-28 13:33): NOT COUNTED as F13. Tool error: h/manual.py waited for the step FPGA_SWITCH_SUBMIT in the Manager's Batch record, but the Manager publishes the steps only after the whole activation. The signal came after the FPGA switch had passed, and the power was cut 3.8 s after that, while the Controller was sending the two Jobs. Kept as an extra sample: runs/F13-X1-at-submission (its record says id F13-01 and hit true; "hit" is wrong for an FPGA load). Result: both Sites OUTCOME_UNKNOWN / JOB_SUBMISSION_OUTCOME_UNKNOWN_DO_NOT_RESUBMIT, one submission each, no Job record on the PPU, next ordinary Batch PASS.
- h/manual.py now follows the PPU's own switch record (read only, runs/F13-0n/switch.jsonl), and a run counts as F13 only when the power was lost before that record said succeeded or failed.

- Phase 5 complete on 2026-12-28 at 13:55: F12-01..03 and F13-01..03 passed (F13-01 before the image write, F13-02 about 10 s after the submit near the expected write, F13-03 after `fpga_loaded` and before the PPU reported success). F13-X1 is an extra sample.
- Phase 6 starts with previous Bundle B. The Z2 clock is about 52 minutes behind the CONTROLLER_HOST after the power cuts; it was not corrected, because nothing in the acceptance version sets it and no contract depends on it. PPU timestamps in this phase are therefore behind.
- Correction of the line above about the Z2 clock: the product does try to synchronise it before the first Job of every Batch (docs/architecture/pre-start-time-sync-v1.md), but it only uses a synchronised local chronyd. This Z2 has no NTP source it can reach (no default route, `chronyc sources` is empty), so every Batch reports `UNTRUSTED_SOURCE / LEAP_NOT_NORMAL` (2,027 times in the current Controller logs) and corrects nothing. The Job ID time window (-900/+300 s) that the same document still names was removed with commit 33493188d; Jobs passed with a difference of 3,145 s. The document is out of date there.
- 2026-12-28 13:57, Owner's words: 「現在先調正再測。」 The first start of the 100 Batches was stopped in its idle window before any Batch was sent (final-100-not-started). The CONTROLLER_HOST already served NTP to the Z2 (`allow LAN_ADDRESS/32`); only the source line on the Z2 was missing. Added /etc/chrony/sources.d/swpc.sources on the Z2 (`server LAN_ADDRESS iburst prefer`). The clock was stepped by +3,144.7 s; difference afterwards about 0.01 s. No product file and nothing on the CONTROLLER_HOST was changed.

- 2026-12-28 14:0x: the Owner put the final 100 Batches on hold until #1904 (Controller as time base) is merged, deployed on both ends and short-tested. They run ONCE, on the version that contains #1904; no before/after comparison. No Batch had been sent. The clock check after the restart was read only: chronyd stepped the clock by 54.4 s, 75 s after the start; difference then below 0.1 ms. The check Batch was not sent.

- 2026-12-28, Owner's words: 「批准 #2002 合併，並依原計畫部署」. The acceptance version changes from eebe0d77e to main 895b20bcd (PR #2002 for #1904). The same main also contains PR #2000 and #2001 (AF-03: Handler session for Mock PPUs, BFF, CLI, machine guide); a physical PPU takes no Handler order. Phases 1 to 5 are reused by impact audit: SWD, FPGA, SAFE_OFF, Receipt and recovery code did not change, except that the Bootstrap RECOVERY retry (60 s) now uses the monotonic clock. boot-id.txt now holds the boot after the restart at 13:58 (the session's own restart, see above).

- 2026-12-28 15:40: 895b20bcd deployed, Z2 first, then Controller; both verified. Temporary NTP source removed from the Z2. #1904 short test (h/short.py), one two-Site Batch each: normal SYNCED; -52 min CORRECTED; +1 h CORRECTED; restart (-54.5 s) CORRECTED; all 8 Jobs PASS. Next: power cut by the Owner while idle, `h/short.py after-power`, then the final 100 Batches.

- 2026-12-28 15:50: idle power cut by the Owner (USB log 15:46:58 to 15:47:09): time-after-power PASS, offset -314.4 s corrected before the first Job. The final 100 Batches start now, once.

- 2026-12-28 17:06: the final 100 Batches ended, 19 of 19 gate lines passed. hb/history_check.py printed two FAIL lines (final-100/history-check.txt, kept). Both come from the scope of the checker: (1) it needs the full log of every permanent file, but 20261227_080234.log was reclaimed by the product on 2026-12-28 00:00:41 UTC, as reported in the hardware fault qualification; the other 10 files are equal line by line; (2) it was given only final-100 as expected Cycles; the 41 others belong to F08 to F13 and recable-1 (29), the short test (10) and the deployment check of 2026-12-27 (2).
