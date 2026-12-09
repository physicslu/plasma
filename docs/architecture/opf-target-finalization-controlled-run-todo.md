# PLASMA Target Finalization / Controlled Run Policy — TODO

> **Status: OWNER DECISION RECORDED — configurable Completion Policy approved (default NO_RESET); data contract merged in #1508; Phase 2 Managed Runtime integration implemented Host-only (Manager → PPU admission → C-3 Worker → ABI-v5 adapter → Receipt); NOT deployed, HIL NOT_RUN**
>
> Date: 2026-11-12 (Asia/Taipei)
>
> Scope: OPF Programming Route / Manager / PPU Site Worker / PS-local OpenOCD adapter / Console.
> This document records the desired behavior only. **No code, Route, Bundle, deployment, or DUT behavior is changed by this document.** A separate implementation Gate 1 and explicit deployment authorization are required.

## Decision

**Default: do not execute `reset run` after an IC programming Job.** The PPU's responsibility is to erase, program, verify and deliver an auditable receipt; successful verification does **not** grant permission to execute the customer's firmware.

This applies to the future default finalization of EMode's `programming` (every legal E/P/V subset), PMode programming, and independent `read` operations. Do not replace `reset run` with another implicit application-start action such as `resume`, a power cycle, or an unqualified reset-to-run sequence.

**Exceptions are permitted only when explicitly selected/authorized and technically qualified:**

1. **Programming-required controlled boot / run-once** — a particular IC, image, Option/Security change, provisioning step, or vendor programming procedure may require executing a target-side step or allowing the new firmware to boot once to finish the programming transaction. Such a step must be supported by source-locked evidence, represented in the exact qualified IC/Programming Route/Recipe, and explicitly admitted within the Job's authorized sequence. A generic programmer must not infer this need from a successful Verify or from an uploaded Bundle's untrusted declaration.
2. **Long-duration / burn-in / firmware-version test** — an operator may explicitly request a controlled RUN after programming to observe Firmware ID, heartbeat, version changes, or other functional behavior. This is a **separate test purpose**, not a prerequisite for ordinary E/P/V PASS and not a hidden step of routine production programming.

A target ROM bootloader or a RAM-resident Flash programming algorithm executing while the programming Provider performs its qualified work is **not automatically the same as launching the newly programmed user application**. The Provider must document this distinction and its boundaries.

## Required policy model (design TODO)

| Policy intent | Default / authority | Expected treatment |
| --- | --- | --- |
| `NO_AUTO_RUN` | **Default** for ordinary Program, Verify, Erase and READ | Do not issue `reset run`, `resume` or equivalent user-application start. Report `RUN_NOT_REQUESTED`; do **not** claim the MCU is guaranteed halted. |
| `PROGRAMMING_REQUIRED_RUN_ONCE` | Exact IC-specific qualified sequence + explicit authorization | Bounded and reasoned boot/run-once, verify its required completion evidence, then apply a qualified post-step final state. If the step fails/ends unknown, fail closed; no silent restart or program retry. |
| `TEST_RUN` | Explicit operator-authorized long-duration test only | Separately identified start/test operation with purpose, duration, Site, image/version expectation, timeout and stop/recovery contract. Observe heartbeat / Firmware ID where available, without conflating that with Flash Verify. |
| `RESET_ASSERTED` / `POWER_OFF_VERIFIED` | Only when separately qualified Site hardware exists | Stronger non-execution guarantee. Not to be simulated by omission of OpenOCD commands. |

Proposed identifiers above are **design vocabulary, not implemented protocol fields**. Do not add a UI control without end-to-end authorization and evidence semantics.

### Necessary safety distinction

- **No `reset run` ≠ proof that an MCU cannot run.** Debug-session shutdown, unplug/replug, watchdog, USB, external NRST, power sequencing and chip-specific halt behavior may cause execution to resume or restart.
- `reset halt` at the beginning of an OpenOCD programming session is the existing qualified preamble for STM32F103 Flash handling. This policy is about **unrequested application execution at finalization**, not removing necessary target reset/halt preconditions or programming algorithms.
- `SAFE_OFF VERIFIED` means the existing PPU Site/resource safe-off checks passed. It is **not** evidence that the MCU is halted, reset-held, unpowered, or executing.
- A formal **guaranteed not running** product requirement needs a qualified per-Site control/observation method (for example independent NRST hold or power switching, including USB/back-power analysis). Until then, the supported claim is only **application RUN not requested by PLASMA**, not **application cannot execute**.
- On FAIL, Cancel, Timeout or `OUTCOME_UNKNOWN`, do not unconditionally `reset run` as a cleanup convenience. Observe/reconcile actual state and preserve safety and forensic evidence before any operator action.
- The explicit test exception must not silently change ordinary production Job behavior, cause auto-retry of an uncertain write, or weaken Resource/Job Binding/Admission checks.

## Implementation status

Repository (Phase 2, Host-only): `_operation_argv()` no longer appends `reset run`; `NO_RESET`
adds no post-operation command, explicit `RESET_HALT` / `RESET_RUN` add one gated command (see
[Programming Profile v2 — Phase 2](opf-programming-profile-v2-provider-neutral.md)).

**Deployed Runtime: unchanged.** The currently deployed Z2 Runtime still ends every session with
`reset run` until this change is deployed; do not report the policy as live.

Related specifications: `docs/architecture/opf-programming-operations-v1.md`, `docs/development/plasma-embedded.md`, `AGENTS.md`.

## Owner-approved configurable Completion Policy (data contract, merged #1508)

The owner approved a configurable Completion Policy with `NO_RESET` as the fixed
default. [Programming Profile v2](opf-programming-profile-v2-provider-neutral.md)
defines it as data, without changing any execution path:

- Values: `NO_RESET` (default; "reset/run not requested", the `NO_AUTO_RUN` intent
  above), `RESET_HALT`, `RESET_RUN`.
- Authority: the Profile's `completion.permitted` lists what may be requested
  (`NO_RESET` always included; no Profile-level default). The Job must request a
  non-default value **explicitly**; an omitted request is `NO_RESET`. The finalizing
  Provider procedure must declare the value. Unpermitted → `FINALIZATION_NOT_AUTHORIZED`;
  undeclared → `FINALIZATION_UNSUPPORTED`. A procedure that always ends in `reset run`
  (today's ABI-v5 adapter) cannot satisfy the default.
- An independent READ is always `NO_RESET` (`READ_FINALIZATION_DENIED`).
- No `reset.set` / `power.set` after the finalizing segment, except `power.set off`
  after `NO_RESET` (`FINALIZATION_HARDWARE_CONFLICT`), so the declared end state cannot
  be contradicted and firmware cannot be started implicitly.
- Requested and observed are separate fields (`finalization_record`): observed is
  `NOT_OBSERVED` unless a Provider/Hardware reports `HALTED` / `RUNNING` / `UNKNOWN`;
  `NO_RESET` is never reported as a verified target state.
- `RESET_RUN` here is the explicit, Job-requested end state only. The purpose-specific
  `PROGRAMMING_REQUIRED_RUN_ONCE` / `TEST_RUN` semantics (bounded duration, evidence,
  stop/recovery) and `RESET_ASSERTED` / `POWER_OFF_VERIFIED` are **not** modelled yet.
- Phase 2 removes the unconditional `reset run` from `ps/runtime/ppu_site_adapter_abi5.py`
  (Host-only; not deployed).

## Implementation TODO (separate Gate 1)

- [ ] Audit current OpenOCD command generation, success/failure/finally behavior, Debug/Halt after shutdown, per-Site power/reset ownership, and effects of READ. Document which target states can actually be proven.
- [ ] Specify a default-deny **Target Finalization Policy** (Host-only data contract: Profile v2 `completion`; Runtime propagation still open), its source of authority (qualified Route/Recipe, not arbitrary Bundle or frontend), allowed state transitions, and the differences between not-requested RUN, halted, held-reset, and off.
- [x] Propagate explicit intent through Manager plan, Job request (`execution_intent`, not the Binding), PPU admission, Site Worker, Provider/OpenOCD and Receipt; reject conflicting/unsupported intent and maintain existing resource identity, safe-off and one-Job execution guarantees. (Host-only, Phase 2)
- [x] Make `NO_AUTO_RUN` (`NO_RESET`) the actual default across E/P/V subsets and READ in the repository, **without changing the required `reset halt` programming preamble**. (Host-only; deployment pending)
- [ ] Define and qualify per-IC `PROGRAMMING_REQUIRED_RUN_ONCE`: vendor evidence, target state, step ordering, maximum duration, observed completion, failure policy and terminal state. Permit only explicit, qualified cases. Do not assume that all flash operations need this.
- [ ] Provide a separately authorized `TEST_RUN` for long-duration A/B firmware/version tests. Bound execution, observe heartbeat/ID as test evidence, provide explicit stop/recovery; never treat heartbeat as a substitute for Verify.
- [ ] Keep post-Verify Run/Boot evidence distinct from Program PASS, and preserve the Manager/PPU raw Receipt and diagnostic data. In particular record **requested vs observed** finalization (Host-only shape: Profile v2 `finalization_record`; Receipt fields still open); do not label unverified electrical target state as verified.
- [x] Phase 3 (Host-only): a Controller-local Profile may permit RESET_HALT / RESET_RUN only within what its base Route permits; the Console offers a per-Job Completion Policy limited to the selected Profile; a Batch freezes the Profile revision. Mock CD exercises RESET_HALT on a Mock fixture Route only; the shipped C8T6 Route permitted NO_RESET only until the owner Gate 1 of 2026-11-29 (R-1 = a): it now permits NO_RESET, RESET_HALT and RESET_RUN, with NO_RESET still the per-Job default.
- [x] Add host-only negative tests: default command sequences have no `reset run`/implicit `resume`; unsupported run is denied; Bundle/frontend declarations cannot override policy; FAIL/Timeout never trigger a hidden RUN; no automatic retry; READ is non-starting. (Phase 2)
- [ ] Plan explicit Site 2 HIL to verify both no-request behavior and authorized test-run behavior using CDC version/heartbeat, SWD observations and (where necessary) NRST/power measurement. Mark absence of physical guarantees `NOT_VERIFIED`, never PASS by inference.
- [ ] Update UI/Manager/Embedded docs and versioned programming qualification when implementation is approved.

## Acceptance criteria

1. An ordinary production E/P/V or READ Job **does not request `reset run` by default**; no implicit alternative starts the user application.
2. An explicitly authorized and qualified programming-required run-once or burn-in test has a distinct purpose, bounded execution, observable evidence and an explicit terminal-state policy.
3. A PASS receipt differentiates Flash content verification, resource `SAFE_OFF`, requested Target Finalization and observed target state; unobserved state is never upgraded to `VERIFIED`.
4. Failure, cancellation and unknown-outcome handling do not unexpectedly launch firmware or silently retry programming.
5. No implementation/deployment/hardware PASS is claimed by this documentation-only TODO.

**Gate boundary:** Document-only. Recording it on `main` authorizes no runtime update, PPU restart, real DUT reset, program, power toggle, or hardware experiment is authorized by this TODO.
