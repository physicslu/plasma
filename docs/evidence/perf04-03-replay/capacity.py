"""Host-only PERF-04-03 replay-storage capacity driver (simulated clock).

Runs the real ``OutputManager`` of the checked-out source with production caps
(1 GiB, 10000 receipts, 900 s window) through ``--days`` of ACKed production at
``--per-hour`` Jobs, in the PPU admission order (window check, admission
maintenance, receipt, Manager ACK) plus periodic maintenance every 60 s.
Version-neutral: a source without ``check_job_admission`` is the baseline.
Prints one JSON line per simulated day and a final summary.
"""
import argparse
import datetime
import json
import sys
import tempfile
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', required=True, help='repository checkout to measure')
    ap.add_argument('--days', type=int, default=30)
    ap.add_argument('--per-hour', type=int, default=60)
    ap.add_argument('--pass-ttl-days', type=float, default=1.0)
    ap.add_argument('--workdir', default=None, help='parent for the private store')
    args = ap.parse_args()
    sys.path.insert(0, str(Path(args.root) / 'software' / 'python'))
    from plasma_core.job_logging import OutputManager, atomic_write_json

    base = datetime.datetime(2026, 12, 7, tzinfo=datetime.timezone.utc).timestamp()
    with tempfile.TemporaryDirectory(dir=args.workdir) as temporary:
        output = OutputManager(Path(temporary) / 'ppu', pass_ttl_days=args.pass_ttl_days)
        candidate = hasattr(output, 'check_job_admission')
        if hasattr(output, 'replay_guard'):
            output.replay_guard = lambda: True  # the Runtime's durable rollback guard (CR01)
        step = 3600 / args.per_hour
        admitted = blocked = 0
        days = []
        for index in range(args.days * 24 * args.per_hour):
            now = base + index * step
            stamp = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
            job_id = stamp.strftime('job-%Y%m%d-%H%M%S-') + f'{index:08x}'
            try:
                if candidate:
                    output.check_job_admission(job_id, now=now)
                output.maintain_receipts(admission=True, now=now)
            except Exception as exc:  # backpressure: the Job is not admitted
                blocked += 1
                continue
            metadata = {'job_id': job_id, 'site_id': 1 + index % 8, 'operation': 'programming',
                        'state': 'success', 'finished_at': stamp.isoformat(),
                        'job_binding': {'ppu_id': 'ppu'}}
            output.write_state(job_id, metadata)
            atomic_write_json(output.job_directory(job_id) / 'result.json',
                              {**metadata, 'details': {'safe_off': True}})
            output.acknowledge_evidence('ppu', metadata['site_id'], job_id,
                                        verified_outcome='PASS', safe_off_verified=True,
                                        debug_evidence_sha256='d' * 64)
            admitted += 1
            if int(now // 60) != int((now + step) // 60):
                output.maintain_receipts(now=now + 1)  # receipt_maintenance_interval_s = 60
            if (index + 1) % (24 * args.per_hour) == 0:
                root = output.root
                row = {'day': len(days) + 1, 'admitted': admitted, 'blocked': blocked,
                       'job_dirs': sum(1 for p in root.iterdir() if p.is_dir()),
                       'tombstones': len(list(root.glob('*/retired-receipt.json'))),
                       'live_receipts': len(list(root.glob('*/result.json'))),
                       'storage_bytes': output.receipt_storage_bytes()}
                days.append(row)
                print(json.dumps(row), flush=True)
        print(json.dumps({'summary': True, 'candidate': candidate, 'days': args.days,
                          'per_hour': args.per_hour, 'admitted': admitted, 'blocked': blocked,
                          'peak_job_dirs': max(d['job_dirs'] for d in days),
                          'final_tombstones': days[-1]['tombstones'],
                          'peak_storage_bytes': max(d['storage_bytes'] for d in days)}))


if __name__ == '__main__':
    main()
