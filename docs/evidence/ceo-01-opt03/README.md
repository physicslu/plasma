# CEO-01 OPT-03: Execution and resource disposition

Gate 1: [#1771](https://github.com/physicslu/plasma/issues/1771). Gate 2: **not approved**. Path 3 manual SWPC Codex, isolated host-only Mock. Source base `8477ad5f3a09f5aeb1de14d344d3fa74109d5533`. No product or Mock changes.

## E01–E05 attribution

The exact-main `programming.py`, `programming_batch.py` and `bootstrap_server.py` SHA256 values matched the imported runtime files. Runtime image: `sha256:5c063f89a0b7eab50612b4ee4e3ec42750605a50467ad30844255d2835d48c81`; current-main Bootstrap server mounted read-only. Cgroup: `cpu.max=15000 100000`, `memory.max=536870912`. An off-tree `/proc` sampler read process CPU ticks, RSS, PSS and threads every two seconds. Sampling perturbs timing, so this is attribution evidence, not a product A/B.

Three consecutive Batches used one warm container, six of eight Mock PPUs, 48 Sites, STM32F103C8T6, a 65,536-byte image SHA256 `7daca2095d0438260fa849183dfc67faa459fdf4936e1bc91eec6b281b27e4c2`, Erase/Program/Verify, retry 0, repeat 1. Each submission had a new journal and one Batch POST. All **144/144 Site attempts PASS**, `safe_off=true`; CLI exit 0 for all; zero OOM kill or restart. The owned diagnostic container was stopped after completion.

| Batch | Manager Batch Time | Cgroup CPU use | Throttled/total periods | Cgroup peak |
| --- | ---: | ---: | ---: | ---: |
| First 48 | 47.301 s | 7.035 s | 456/533 | 362.0 MiB |
| Second 48 | 41.897 s | 7.036 s | 462/506 | 375.0 MiB |
| Third 48 | 45.702 s | 7.628 s | 503/547 | 386.3 MiB |

Across the sampled first-to-second window, Manager used 6.55 CPU seconds; RSS began at 180,440 KiB and ended at 192,600 KiB, with 194,204 KiB sampled peak. PSS began at 171,388 KiB and ended at 183,750 KiB. Manager threads peaked at 106 during the first Batch, fell to 3 afterward, peaked at 104 during the third Batch and fell to 3 afterward. Post-third RSS/PSS were 193,804/184,955 KiB. Container-wide processes include Manager, PPU Gateway/Bootstrap/runtime, Web and the diagnostic/CLI. The prior [#1774](https://github.com/physicslu/plasma/issues/1774) 1-core comparator was 18.012 s for 64 Sites versus 68.816–72.093 s at 0.15 core under a different sample set; no new 1-core comparison was run here.

Source review found bounded Run (64), Batch (32), read-output and Bundle caches. Per-Run workers and Batch lane threads ended after each Batch. Fleet Status defensive copies protect shared mutable observations; their removal would need ownership proof. The earlier #1774 off-tree probe measured summed Production Log lock wait/hold/fsync; OPT-01 separately changes that path in draft [#1779](https://github.com/physicslu/plasma/pull/1779). These overlapping durations are not additive wall-time savings. Three-Batch RSS and cgroup peak growth can reflect retention or allocator high-water; a leak is **NOT_VERIFIED**, and [#1772](https://github.com/physicslu/plasma/issues/1772) P0 findings remain open.

## E06–E07 disposition

No proven unnecessary CPU, copy, thread or retained object outside OPT-01, OPT-02 and OPT-04 justified a shared production edit. No speculative cache, framework, limit or timeout was added. Three consecutive 48-Site diagnostics and bounded-state source review: **PASS** as observations. No product candidate exists: three matched before/after samples, 32/64-Site OPT-03 comparisons and a new 1-core comparison **NOT_RUN**. No before/after or cumulative performance claim. Physical PPU/FPGA/DUT **NOT_RUN**. Exact-HEAD evidence PR CI pending.

Private CLI SHA256: `d032c97a387532155d6b0f3d1fe9c86552890192ff08d0aa0986f750552550b0`, `29aa6f648f02982210c86a47f1b10b55fccc35201c6336a66254cee16c1fd488`, `5e5c477a65d362fcba986b6e0e174cd65339431e33ada152675cb46abc4a7545`. Private process CSV SHA256: `9f3598041fe830e5730cb832c2e38bcfdea62d452a8f8ff843d30c08b2ff58f5`, `a23231c51d078bc6617a566db1c4fc0fb96a7a56e22d94de21f322ea194c343f`. No payloads, secrets or transcripts are published.
