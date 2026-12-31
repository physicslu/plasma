# Export and remove FAIL evidence of a PPU (#1870)

The raw programmer output of a failed Job exists only on the PPU, readable by root
only. Nothing removes it by itself. Do this when the Console shows `Storage Low`
or `Storage Full`, or before a PPU is taken out of service. The rules are in
[PPU execution ownership](../architecture/ppu-execution-ownership.md).

1. **List.** `removable` says whether a record may be removed, `reason` why not.

   ```bash
   ssh $PPU sudo /usr/bin/python3 /opt/plasma/bootstrap/ppu_site_evidence.py list
   ```

2. **Export** by Job ID, or by record name for a record without one.

   ```bash
   ssh $PPU sudo /usr/bin/python3 /opt/plasma/bootstrap/ppu_site_evidence.py \
     export $JOB > evidence.tar
   ```

3. **Check the copy** on the Controller. Keep it where it is backed up.

   ```bash
   mkdir copy && tar -xf evidence.tar -C copy && cd copy
   sha256sum -c SHA256SUMS && sha256sum SHA256SUMS
   ```

   No `SHA256SUMS` in the tar: the export was cut off. Export again.

4. **Remove**, with the hash that step 3 printed for `SHA256SUMS` itself.

   ```bash
   ssh $PPU sudo /usr/bin/python3 /opt/plasma/bootstrap/ppu_site_evidence.py \
     remove $JOB --manifest-sha256 $HASH --operator $NAME
   ```

| Answer | Meaning |
|---|---|
| `REMOVED`, exit 0 | All files are gone. `record` names the durable record |
| `INTERRUPTED`, exit 75 | Production needed the PPU. Run the same command again later |
| `PPU_BUSY` | A Job, a Batch or a deployment runs, or the Runtime is down. Nothing was removed |
| `MANIFEST_DIFFERS`, `FILE_CHANGED` | The files are not the exported ones. Export and check again |
| `REMOVAL_RECORD_DAMAGED` | A record of an earlier call with this hash, by any operator, is damaged or does not name exactly the Jobs of the manifest with one FAIL ACK each. This call removed nothing. Keep that file and report it |
| `NOT_FAIL`, `ACK_IS_PASS`, `OLDER_RECORD`, `NOT_ACKNOWLEDGED`, `DAMAGED`, `INCOMPLETE` | This record is export only. `ACK_IS_PASS`: a failed attempt of a Job that ended as PASS. A FAIL acknowledged before this release is `NOT_ACKNOWLEDGED`. If one Job has such a record, none of the chosen ones is removed |
