# Commands as used

`<front>` is the HTTPS address of the documented Caddy rule. The credential file holds the machine's secret and is never shown.

## CLI on the Controller
```
scripts/plasmactl program submit --target z2:1,2 --icpn STM32F103C8T6 --operations erase,program,verify \
  --bundle fw.zip --quiet --journal job-1.json
scripts/plasmactl program receipt --batch-id <batch>
scripts/plasmactl program history --date 2026-12-28 --limit 1000
```
One Batch, 100 Jobs: add `--repeat 50 --replace-ic no --wait-timeout 3000`.

## CLI on another host
The same commands with `--manager-url <front> --credential-file cell-a.token`; a private CA is given with `SSL_CERT_FILE=ca.crt`.

## Work Order, CLI
```
scripts/plasmactl work-order submit --work-order WO-1 --revision 1 --lot LOT-1 --target-quantity 9 --max-makeup 0 \
  --target z2:1,2 --icpn STM32F103C8T6 --operations erase,program,verify --bundle fw.zip
scripts/plasmactl program submit ... --work-order WO-1 --work-order-revision 1 --load-seq 1
scripts/plasmactl work-order show --work-order WO-1
```
`--load-seq` rises by one for each new load of ICs.

## Machine REST API
Every request has `Authorization: Bearer <credential>`. The complete client is `tools/rest.py`.
```
POST <front>/api/machine/programming/starts            {"kind":"batch"}                      -> start.start_id
POST <front>/api/machine/programming/batches           {"start_id", "icpn", "operations", "targets", "bundle_base64",
                                                        "retry_limit":0, "stop_policy":{"kind":"never"},
                                                        "work_order":{"work_order_id","revision","load_seq"}}   (work_order only for an order)
GET  <front>/api/machine/programming/batches/<batch>
GET  <front>/api/machine/programming/starts/<start>     after a lost answer: ask, never send again
POST <front>/api/machine/programming/work-orders        order with source_sha256 = SHA-256 of the submitted file
GET  <front>/api/machine/programming/work-orders/<id>
GET  <front>/api/machine/programming/history?date=2026-12-28
```

## Machine credential (Owner, on the Controller)
```
python -m plasma_manager.machine_auth --config manager.yaml issue --days 1 --token-file cell-a.token \
  --site z2:1,2 --action observe --action submit --operation erase --operation program --operation verify cell-a
python -m plasma_manager.machine_auth --config manager.yaml revoke cell-a
```
