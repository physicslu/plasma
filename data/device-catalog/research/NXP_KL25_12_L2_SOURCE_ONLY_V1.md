# NXP KL25: twelve bounded Source-only L2 records

This follows the [merged #1705 policy](https://github.com/physicslu/plasma/pull/1705),
not the old KL25 CANDIDATE-only review. It admits only normal, unlocked,
halted RUN operations in the ordinary P-Flash suffix. It is not a boot-from-blank
image, an executable route, installed-runtime attestation, HIL, or permission to
program an IC. The selector may list the L2 exacts; no actual Job execution
authority is conferred. Historical evidence remains byte-identical.

## Source boundary

- [NXP KL2x Package/Quality](https://www.nxp.com/products/KL2x?tab=Package_Quality_Tab):
  all 12 exact NXP order codes are Active and each 12NC is captured in the
  [row packet](nxp-kl25-12-l2-source-only-v1.json). [Datasheet Rev.5](https://www.nxp.com/docs/en/data-sheet/KL25P80M48SF0.pdf)
  p.2 and §7 define exact capacities and the main-production revision field;
  §5.1 maps SWD_CLK, SWD_DIO, RESET_b, VDD, VSS, VDDA and VSSA by package.
- [KL25 RM Rev.3](https://community.nxp.com/pwmxy87654/attachments/pwmxy87654/kinetis/8734/1/KL25P80M48SF0RM.pdf)
  §§9, 12.2.7, 12.2.13–14 and Ch.27 bind the SWD transport, KL25
  SIM_SDID family/subfamily/series, SRAM/package/REVID fields, one P-Flash bank
  and FTFA. The nominal family match is `0x25100000 / 0xfff00000`; the
  CFG DPIDR is not silicon identity. FCFG1 size codes 3/5/7 and the documented
  128 KiB code 15 agree with the specified MAXADDR0 and single P-Flash bank.
  SKU revision is the datasheet's main ordering code, with separate review of
  [1N97F](https://www.nxp.com/docs/en/errata/KINETIS_L_1N97F.pdf) and
  [2N97F](https://www.nxp.com/docs/en/errata/KINETIS_L_2N97F.pdf) documented
  conditions. No lot, mask or physical REVID read is asserted.
- Pinned OpenOCD [KL25 CFG](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/tcl/target/kl25.cfg)
  includes [klx.cfg](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/tcl/target/klx.cfg),
  which selects SWD directly, allocates 1 KiB SRAM, and registers the
  [kinetis FTFA route](https://github.com/openocd-org/openocd/blob/5088db4c9154ca833c6d558381074b33672e127a/src/flash/nor/kinetis.c#L2564-L2591).
  Existing ARMv7 [NoInit run](https://github.com/physicslu/plasma/actions/runs/47629271608)
  example applies only to parser behavior for MKL25Z128VLK4, not the other
  exacts or any executed operations. Independent exact applicability is below.
- Probe reads SIM_SDID/FCFG. Erase uses physical 1 KiB sectors and Program uses
  FTFA 4 B aligned longwords to erased locations, including the pinned SRAM
  loader. Read uses mapped Flash and generic image verification uses target
  memory, not full-block Read-1s Section. The pinned driver blank-check prefers
  Read-1s Block, then checks sectors, so it does not rely on full-block
  Read-1s Section (erratum e5751). Normal scope is halted RUN, known available
  work area and Flash clock, 1 MHz SWD, 3.0–3.6 V (nominal 3.3 V),
  0–85°C. The 2N97F power-up erratum e6665 is outside that bounded voltage.
  Abnormal status propagation/timeout robustness remain separate engineering
  work; the evidence does not assert operation-error recovery.

| NXP physical Flash | Exact count | Source-qualified contiguous region | Program / erase |
|---:|---:|---|---|
| 32 KiB | 4 | `[0x0800, 0x8000)` | 4 B / 1 KiB |
| 64 KiB | 4 | `[0x0800, 0x10000)` | 4 B / 1 KiB |
| 128 KiB | 4 | `[0x0800, 0x20000)` | 4 B / 1 KiB |

The source shows ordinary writes/erases in the FCF sector can implicitly touch
the FCF. The entire FCF sector `[0x0400, 0x0800)` and the first vector
sector are outside every profile; no workaround, security change, unlock,
mass erase, unaligned write, or complete blank-device boot image is admitted.
This is a Catalog review. Existing OPF/bundle, execution authorization and
physical qualification remain unchanged.
