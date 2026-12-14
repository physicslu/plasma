# CEO-01 OPT-02: Communication flow disposition

Gate 1: [#1771](https://github.com/physicslu/plasma/issues/1771). Gate 2: **not approved**. Path 3 manual SWPC Codex, non-root, isolated host-only Mock. No product code or Mock behavior was changed; this is an evidence-only disposition. No merge, deployment, Render mutation, shared-service restart or hardware work occurred.

## N01–N06 findings

The Manager-to-PPU flow uses Fleet liveness, readiness, Node and Status reads; Bootstrap status, assets and authentication; then Batch reservation, per-Site initial admission, Plan and fresh pre-submit admission. Fleet's current `observe_status` already coalesces overlapping Status reads. Initial Site evidence is reused for its immediately following Plan; later admission is deliberately fresh. The previously failed Health Read optimization in [#1774](https://github.com/physicslu/plasma/issues/1774) was not repeated.

A diagnostic-only, off-tree socket counter recorded completed send and receive bytes for Manager connections to the eight Mock PPU loopback addresses. It logged method and path without query strings or payloads. The counter ran inside the Manager process and may perturb timing; its Batch Time is **not** an A/B performance result. The exact-main diagnostic used base image `sha256:5c063f89a0b7eab50612b4ee4e3ec42750605a50467ad30844255d2835d48c81` plus the one current-main Bootstrap server source file that differed from that image, mounted read-only. Other relevant installed Manager and PPU source hashes matched base `de7ce51b1fa8e4d9f2de0ddf0d6b1fdb06d9ad56`. The mounted file SHA256 was `3aa25be6c761264931585bb5bd104a5bc471d21665a20aed722c620aabdc3156`.

Diagnostic conditions: 0.15 core / 512 MiB, isolated network, 8 Mock PPUs, 48 Sites, STM32F103C8T6, the 65,536-byte image SHA256 `7daca2095d0438260fa849183dfc67faa459fdf4936e1bc91eec6b281b27e4c2`, Erase/Program/Verify, retry 0, repeat 1. One Batch POST; 48/48 attempts PASS with Mock `safe_off=true`; CLI exit 0; Manager Batch Time 46.203 seconds; zero OOM kill or restart. After completion, each PPU reported `busy=false`, active Job count 0 and reservation `NONE`.

| Manager → PPU request | Actual count |
| --- | ---: |
| Gateway `GET /api/health/ready` | 206 |
| Gateway `GET /api/status` | 179 |
| Gateway `GET /api/auth/challenge` | 114 |
| Gateway `GET /api/health/live` | 104 |
| Gateway `GET /api/node` | 104 |
| Bootstrap `GET /v1/auth/challenge` | 98 |
| Bootstrap `GET /v1/status` | 76 |
| Gateway `POST /api/jobs` | 42 for 48 Jobs |
| Other Manager → PPU requests | 168 |
| **All Manager → PPU requests** | **1,091** |

Actual completed socket bytes within the Batch observation window: **4,571,939 sent / 2,547,542 received**. These include HTTP headers and bodies on Manager-to-PPU sockets; they exclude Controller/CLI-to-Manager and PPU-internal traffic. Direct post-Batch reads found Gateway readiness bodies of 121–124 bytes and full Status bodies of 2,851–9,736 bytes, depending on PPU state. Status carries all Sites and Resource state, while readiness is PPU-wide; the current Gateway rejects a Site filter on `/api/status`.

The earlier same-image diagnostic without the current Bootstrap server file gave 1,076 requests, 5,096,621 bytes sent and 2,526,604 received, with 48/48 PASS; it is historical comparison only, not exact-main evidence. Differences in grouping and startup state mean the two diagnostics are not a product A/B comparison. Private raw exact-main wire CSV and CLI SHA256: `1054cfb1c5017f83a90854cda2db7901ee69a7c66f9a4c5bc01a03e4806aa703` / `8d8cabb0d391b44094f0439cec1da78cd67c381e3fe9c05c03d1094bb9a76819`.

No request was removed: liveness and readiness have distinct failure classifications; Node and Status cross-check identity and topology; authentication challenges bind current credentials; per-Site Status checks preserve freshness, ownership, reservation and Resource identity. Removing or caching these without a proven equivalent would weaken current admission. There is no measured unnecessary copy or transport operation that justifies a production change. A new Site-filtered PPU Status API or connection-pooling layer would change the cross-layer contract and requires separate causal evidence and, if material, revised Gate 1. No cache, timeout, retry or thread limit was added.

## N07 validation and status

Manager client and Fleet contract tests: **25 PASS**, exit 0. Exact-HEAD CI remains pending for this evidence-only PR. No product candidate exists, so three matched A/B samples and a before/after Batch Time claim are **NOT_RUN**. 32/64-Site and 1-core OPT-02 diagnostic runs are **NOT_RUN**; historical #1774 results remain background only. Physical PPU/FPGA/DUT: **NOT_RUN**. All six #1774 findings remain open. No cumulative CEO-01 performance claim is made.
