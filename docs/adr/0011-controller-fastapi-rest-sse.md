# ADR-0011: Controller API modernization with FastAPI and SSE

Status: Proposed implementation under owner-approved Phase 1 Gate 1 (2026-11-30); not merged or deployed.

## Context

The inspected baseline is d3679f42c0bc4b5e79e5050035691e52e3da3fd5. The installed plasma-manager entrypoint is plasma_manager.bootstrap_server:main. Its handler extends plasma_manager.server.PlasmaManagerHandler; both participate in the HTTP contract. The base serve function owns registry recovery, observation persistence, poller startup and shutdown. The Python distribution is shared with the PPU.

## Decision

1. Phase 1A replaces the Controller Manager HTTP transport with FastAPI/Uvicorn, retaining the existing REST paths, methods, status codes, error envelopes, binary responses, security headers and exact managed relay allowlist. No permanent parallel legacy server.
2. Keep existing domain ownership, durable journals, operation gates, PPU authentication and unknown-outcome reconciliation. Use one service process with shared coordinator state; do not run blocking domain operations on the ASGI event loop.
3. Install FastAPI dependencies only for Controller deployments, not the PPU package installation path. Preserve service entrypoint and configured bind addresses.
4. Phase 1B adds authenticated same-origin SSE via Manager and BFF; Phase 1C migrates the affected React polling consumers. Preserve REST snapshots and durable Cycle History as authoritative. Reconnect must recover gaps; slow subscribers must not block execution. Events are notifications, not commands.
5. No PPU API, runtime, FPGA, hardware or deployment changes in this Gate 1. Manager-to-PPU polling remains unchanged.

## Acceptance

Preserve applicable existing test assertions, including DNS-independent bind, managed relay denial, binary output, persistence and lifecycle safety. Adapt transport-specific fixtures only as necessary. Verify existing REST behavior before adding SSE. Test SSE reconnect, authorization, bounded subscriber resources and snapshot recovery before removing corresponding UI polling. Run affected host-only CI and Mock PPU integration; report exact-head evidence and any unrun checks. No physical HIL claim. Gate 2 governs merge.

## Consequences

OpenAPI documentation and typed schemas can reduce hand-maintained HTTP infrastructure. Framework defaults must not silently change validation or error semantics. New dependencies and streaming lifecycle introduce regression risk. No claim of measured latency, CPU, RAM or programming throughput improvement until measured.

## Packaging migration gap

The current product runtime is a Python zipapp with vendored PyYAML, built by scripts/control-station-runtime.py. It is required to run without installing packages on the target. A Python extra alone does not satisfy that product contract. The production entrypoint must not switch until the Controller artifact supplies the full ASGI dependency closure, including platform/interpreter-compatible native extensions (for example pydantic-core when used), licenses, and isolated import paths. Keep the existing entrypoint until the same artifact passes offline smoke tests for supported Controller targets. Do not expand PPU dependencies or rely on an ambient site-packages installation.

This ADR is a decision record, not evidence that implementation or acceptance is complete. Update the affected development contracts alongside implementation.
