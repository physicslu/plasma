# Configuration reference

Each module has its own configuration. There is no global configuration file and no
second place for the same value. A user does not edit these files for programming: the
settings of a Job belong to the Config and the Project (see
[Programming Profile](../architecture/opf-programming-profile-v2-provider-neutral.md)).

**Which value counts:** a command line option of the service, then the file or the
environment variable, then the default. A change takes effect at the next start of the
service, unless the table says otherwise.

## PPU: `/etc/plasma/ppu.yaml`

Read by the PPU Runtime and the Gateway. An update keeps the file. The Console writes the
Sites; see [PPU Site configuration](../architecture/ppu-site-configuration.md). A wrong or
unknown field stops the start; the error names the field and the reason.

| Field of `server` | Default | Allowed | Meaning |
|---|---|---|---|
| `host`, `port` | 127.0.0.1, 9900 | text, 1 to 65535 | address of the Runtime |
| `output_root`, `log_root` | `output`, `logs` | folder | Receipts and logs; relative to the file |
| `max_supported_sites` | 8 | 1 to 8 | number of Sites |
| `max_concurrent_jobs` | 2 | 1 to `max_supported_sites` | Jobs at the same time |
| `max_queue_depth_per_site` | 16 | 1 or more | waiting Jobs of one Site |
| `receipt_abnormal_ttl_days` | 30 | above 0 | how long the Receipt of a failed Job stays |
| `receipt_max_count` | 10000 | 1 or more | most Receipts |
| `receipt_max_storage_bytes` | 1 GiB | 1 or more | most storage for Receipts |
| `receipt_maintenance_interval_s` | 60 | above 0 | time between two cleanups |
| `server_log_max_days`, `server_log_max_bytes` | 30, 1.25 GiB | above 0 | limits of `server.log` |
| `max_metadata_bytes`, `max_map_bytes`, `max_binary_bytes` | 64 KiB, 1 MiB, 64 MiB | 1 or more | largest input |

| Field of `sites[]` | Default | Allowed |
|---|---|---|
| `id` | none | 1 to `max_supported_sites`, each one once |
| `enabled` | false | true, false |
| `interface` | mock | mock, openocd, fpga |
| `register_base` | none | address, for example `0x43C00000` |
| `target`, `mock`, `openocd` | none | settings of the Mock or the interface |

**Deprecated**, accepted and checked but without effect on a Job of a Controller:
`server.receipt_pass_ttl_days`, and per Site `operation_timeout_s`, `max_retries`,
`retry_backoff_s`. The three Site fields are only the defaults of the PPU's own TCP protocol
when a request leaves them out. Use the Job Timeout and the Job Retry of the Config.

`ppu` holds `id`, `facility_id` (1 to 128 letters, digits, `.`, `_`, `-`), `model` and
`display_name` (1 to 256 characters). The network address of a PPU is a separate setting of
the Console (DHCP or a fixed IPv4 address).

## Controller: `manager.yaml`

Linux: `~/.config/plasma/control-station/manager.yaml`. A wrong or unknown field stops the
start.

| Field of `manager` | Default | Allowed |
|---|---|---|
| `host` | 127.0.0.1 | this computer only |
| `port` | 18180 | 1 to 65535 |
| `request_timeout_s` | 2 | above 0, up to 60 |
| `poll_interval_s` | 2 | 0.1 to 300 |
| `observation_db_path`, `registry_state_path` | none | absolute path |

`ppus` is a list of `endpoint` (HTTP or HTTPS address of a PPU) and `alias`.

## Controller: environment variables

They belong to the service file of the platform (`controller/packaging/`). On Linux use a
systemd drop-in; an update replaces the service file itself.

| Variable | Default | Meaning |
|---|---|---|
| `PLASMA_PRESTART_TIME_SYNC_THRESHOLD_MS` | 100 (1 to 1000) | difference from which the clock of a PPU is set |
| `PLASMA_PRESTART_TIME_SYNC_BUDGET_MS` | 1000 (100 to 5000) | time for one request |
| `PLASMA_CATALOG_SQLITE_DB` | set by the service | Catalog and Profiles |
| `PLASMA_MOCK_RUNTIME_PROFILE_PATH` | set by the service | settings of the Mock |
| `PLASMA_MANAGER_API_URL` | set by the service | address of the Manager, for the Console |
| `PLASMA_MANAGER_PPU_ALIAS` | empty (`console.env`) | selected PPU |

A wrong value of the two time variables does not stop a Batch: the clock is not checked and
the record of the Batch shows `PPU_TIME_SYNC_UNAVAILABLE`. See
[Pre-start time sync](../architecture/pre-start-time-sync-v1.md).

The Modbus Handler has its own file, `/etc/plasma-modbus/<name>.env`; see
[Modbus TCP adapter](modbus-adapter.md).

## Fixed on purpose

These values are in the code. They are not settings, because another value would weaken a
protection or break an agreement between two programs.

| Value | Time | Why |
|---|---|---|
| `B2_ADMISSION_TTL_S` | 1 h | A Bundle that the PPU has admitted can be activated only this long. Part of the authorization |
| `UPLOAD_COMMITTED_GRACE_S` | same as above | A complete upload stays as long as it may still be used. Bound to the value above |
| `UPLOAD_RECEIVING_RETENTION_S` | 24 h without a new part | An interrupted upload can go on; after that the storage is freed |
| `ROOT_BUNDLE_LOAD_TIMEOUT_S` | 600 s | Longest loading of an FPGA Image; after it the PPU ends the loading itself. The PPU ends the whole FPGA switch after 900 s; the Manager (`FPGA_SWITCH_RESULT_S`) waits 960 s for the result |

Cleanup never removes an upload that a deployment record still names, and removes nothing when
a record cannot be read. The same group holds input and memory limits, ABI versions, register
addresses and the Hardware Watchdog (#2084).
