"""Host-only PERF-03R measurement using existing source-native lane fixtures.

Real Manager planning/verification/journals; source-native EventGateway models
PPU execution at fixed wall timing. PPU transfer bytes are serialized payload
bytes, not Ethernet overhead. Manager GET uses an actual loopback HTTP server.
Each invocation measures one sample in a fresh process and private directory.
"""
import argparse
import base64
import collections
import concurrent.futures
import hashlib
import http.client
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer


def summarize(directory, output):
    """min/median/max of every numeric metric per version x workload.

    Every raw sample is listed with its SHA256 and failure, failures included.
    """
    groups = collections.defaultdict(list)
    files = []
    for path in sorted(Path(directory).glob('*.json')):
        raw = path.read_bytes()
        data = json.loads(raw)
        files.append({'file': path.name, 'sha256': hashlib.sha256(raw).hexdigest(),
                      'version': data.get('version'), 'workload': data.get('workload'),
                      'sample': data.get('sample'), 'source_sha': data.get('source_sha'),
                      'failure': data.get('failure')})
        groups[(data.get('version'), data.get('workload'))].append(data)
    summary = {}
    for (version, workload), samples in sorted(groups.items()):
        passed = [d for d in samples if not d.get('failure')]
        keys = sorted({k for d in passed for k, v in d.get('metrics', {}).items()
                       if isinstance(v, (int, float))})
        stats = {}
        for key in keys:
            values = [d['metrics'][key] for d in passed if isinstance(d['metrics'].get(key), (int, float))]
            stats[key] = {'min': min(values), 'median': statistics.median(values), 'max': max(values)}
        summary[version + '/' + workload] = {
            'samples': len(samples), 'passed': len(passed),
            'failures': [d.get('failure') for d in samples if d.get('failure')],
            'source_sha': sorted({d.get('source_sha') for d in samples}),
            'conditions': samples[0].get('conditions'), 'metrics': stats}
    Path(output).write_text(json.dumps({'files': files, 'summary': summary}, indent=1) + '\n')


def main():
    if len(sys.argv) == 4 and sys.argv[1] == '--summarize':
        summarize(sys.argv[2], sys.argv[3])
        return 0
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', required=True)
    ap.add_argument('--version', required=True)
    ap.add_argument('--workload', choices=['B01', 'B02', 'B03', 'B04', 'B05'], required=True)
    ap.add_argument('--sample', type=int, required=True)
    ap.add_argument('--output', required=True)
    ap.add_argument('--cycles', type=int, default=40)
    args = ap.parse_args()
    root = Path(args.root).resolve()
    sys.path[:0] = [str(root / 'software/python'), str(root)]
    from tests.test_programming_batch_lanes import Harness
    from tests.test_programming_batch_targets import one, with_start
    from tests.test_bundle_programming_workflow import image
    from plasma_core.job_logging import OutputManager, atomic_write_json
    from plasma_manager.bootstrap_server import BootstrapPlasmaManagerHandler
    from plasma_manager.config import ManagerConfig
    from plasma_manager.fleet import FleetAggregator
    from plasma_manager.poller import FleetPoller
    import plasma_manager.programming as programming
    import plasma_manager.programming_batch as batch_module
    ppus, sites = {'B01': (1, 1), 'B02': (1, 8), 'B03': (8, 1),
                   'B04': (8, 8), 'B05': (8, 8)}[args.workload]
    cycles = args.cycles if args.workload == 'B05' else 1
    if args.workload == 'B05':
        programming.MAX_RUNS_RETAINED = 16
        batch_module.MAX_BATCHES_RETAINED = 2
    guard = threading.RLock()
    metrics = collections.Counter()
    posts, command_sizes, dispatch_delays, get_latencies, rss_trace = [], [], [], [], []
    executions, verified, terminal_seen, periodic = set(), {}, collections.Counter(), set()
    running, ready, terminal_at = set(), {}, {}
    stamps = {'first': None, 'peak': 0}
    errors = []
    transport_errors = []
    clock = time.monotonic
    duration = 0.05
    source_sha = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    source_status = subprocess.check_output(['git', '-C', str(root), 'status', '--porcelain'], text=True)
    result = {'version': args.version, 'workload': args.workload, 'sample': args.sample,
              'source_sha': source_sha, 'source_dirty': source_status,
              'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'scope': 'existing host EventGateway timing model + real Manager engine and loopback GET',
              'conditions': {'ppus': ppus, 'sites_per_ppu': sites, 'cycles': cycles,
                  'mock_job_s': duration, 'retry_limit': 0, 'timeout_s': 300,
                  'journal_history': 'one fresh issued Start, no previous Run/Batch; private sample directory',
                  'image_sha256': hashlib.sha256(image()).hexdigest(),
                  'test_run_retention': 16 if cycles > 1 else None,
                  'test_ppu_receipt_count': 2 * sites if cycles > 1 else None,
                  'ppu_store_serialization': 'per-PPU lock, as the single asyncio Runtime loop'}}
    with tempfile.TemporaryDirectory(prefix='perf03r-sample-', ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp)
        aliases = tuple('ppu' + str(i) for i in range(ppus))
        h = Harness(folder, range(1, sites + 1), aliases=aliases)
        h.workflow.job_deadline_s = 300
        h.workflow.poll_interval_s = h.workflow.job_poll_interval_s = 0.02
        is_candidate = hasattr(OutputManager, 'maintain_receipts')
        stores = {alias: OutputManager(folder / 'ppu-receipts' / alias) for alias in aliases}
        if is_candidate and cycles > 1:
            # Reduced test cap = 2 x Sites/PPU: one in-flight Cycle plus one
            # ACK-pending Cycle fit, so cleanup pressure, not admission
            # starvation, is exercised. Product default stays 10000.
            for store in stores.values():
                store.max_receipts = 2 * sites
                store.max_storage_bytes = 4 * 1024 * 1024
        def size(path):
            return sum(p.stat().st_size for p in path.rglob('*') if p.is_file()) if path.exists() else 0
        store_locks = {alias: threading.RLock() for alias in aliases}
        def _save_job(alias, job):
            if not isinstance(job, dict) or job.get('state') not in programming.JOB_TERMINAL:
                return job
            job_id = job['job_id']
            child = h.gateways[alias].jobs.get(job_id)
            if child is None:
                return job
            post = child.posts[-1]
            full = {**job, 'original_job_binding': post['job_binding'],
                    'stage_events': [{'stage': stage, 'state': 'completed', 'sequence': i}
                                     for i, stage in enumerate(('erase', 'program', 'verify'), 1)],
                    'attempt_history': [{'attempt': 1, 'state': job['state']}]}
            directory = stores[alias].job_directory(job_id)
            if not (directory / 'retired-receipt.json').exists() and not (directory / 'result.json').exists():
                stores[alias].write_state(job_id, {k: v for k, v in full.items() if k != 'result'})
                atomic_write_json(directory / 'result.json', {
                    **full['result'], 'job_id': job_id, 'site_id': job['site_id'],
                    'operation': job['operation']})
            return full
        def save_job(alias, job):
            with store_locks[alias]:
                return _save_job(alias, job)
        for alias, gateway in h.gateways.items():
            original = gateway.relay
            store = stores[alias]
            def before(post, alias=alias, gateway=gateway, store=store):
                job_id = post.get('job_id') or 'job-' + str(len(gateway.jobs) + 1)
                key = (alias, job_id)
                with guard:
                    if key in executions:
                        raise AssertionError('duplicate execution')
                    executions.add(key)
                    running.add(key)
                    stamps['peak'] = max(stamps['peak'], len(running))
                    stamps['first'] = stamps['first'] or clock()
                    if (alias, post['site_id']) in ready:
                        dispatch_delays.append(clock() - ready[(alias, post['site_id'])])
                with store_locks[alias]:
                    if hasattr(store, 'check_job_admission'):
                        store.check_job_admission(job_id)  # PERF-04-03 enqueue order
                    if is_candidate:
                        store.maintain_receipts(admission=True)
                    store.write_state(job_id, {'job_id': job_id, 'site_id': post['site_id'],
                        'operation': 'programming', 'state': 'queued', 'job_binding': post['job_binding']})
                gateway.release[post['site_id']].clear()
                def complete():
                    with guard:
                        running.discard(key)
                        terminal_at[key] = clock()
                    with gateway.lock:
                        gateway.active.pop(post['site_id'], None)
                    gateway.release[post['site_id']].set()
                threading.Timer(duration, complete).start()
            gateway.before_post = before
            def transport(method, path, alias=alias, gateway=gateway, store=store, original=original, **kw):
                if method == 'POST' and path == '/api/jobs':
                    body = json.loads(kw['body'])
                    jobs = body.get('jobs', [body])
                    with guard:
                        metrics['ppu_command_count'] += 1
                        command_sizes.append(len(jobs))
                        posts.append({'ppu': alias, 'sites': [job['site_id'] for job in jobs],
                                      'at_s': clock()})
                        if 'asset_base64' in body:
                            metrics['image_transfer_count'] += 1
                            metrics['image_transfer_bytes'] += len(body['asset_base64'].encode())
                if method == 'POST' and path.endswith('/evidence-ack') and is_candidate:
                    with store_locks[alias]:
                        # Runtime ACK only writes the marker; cleanup happens at
                        # admission and in the periodic maintenance task.
                        store.acknowledge_evidence(**json.loads(kw['body']))
                    return 200, {}, b'{"ok":true}'
                if method == 'GET' and path.startswith('/api/status?job='):
                    # Native lane fixture blocks this read until terminal; the
                    # real Runtime returns queued/running immediately instead.
                    job_id = path.split('=', 1)[1]
                    child = gateway.jobs[job_id]
                    site = child.posts[-1]['site_id']
                    with gateway.lock:
                        child.polls = 1 if gateway.release[site].is_set() else 0
                        status, headers, raw = child.relay(method, path, **kw)
                    data = json.loads(raw)
                    data['job'] = save_job(alias, data['job'])
                    metrics['status_request_count'] += 1
                    periodic.add((alias, 'job:' + str(threading.get_ident())))
                    if data['job']['state'] in programming.JOB_TERMINAL:
                        terminal_seen[(alias, job_id)] += 1
                        metrics['terminal_evidence_bytes'] += len(json.dumps(data['job']).encode())
                    return status, headers, json.dumps(data).encode()
                if method == 'GET' and path.endswith('/receipt'):
                    job_id = path.split('/')[3]
                    child = gateway.jobs[job_id]
                    with gateway.lock:
                        child.polls = 1
                        _, _, raw = child.relay('GET', '/api/status?job=' + job_id, **kw)
                    full = save_job(alias, json.loads(raw)['job'])
                    return 200, {}, json.dumps({'ok': True, 'job': full}).encode()
                if method == 'GET' and path.startswith('/api/status'):
                    metrics['status_request_count'] += 1
                    frame = sys._getframe()
                    caller = None
                    while frame:
                        if frame.f_code.co_name == '_poll_job':
                            caller = 'job:' + str(threading.get_ident())
                            break
                        frame = frame.f_back
                    if caller:
                        periodic.add((alias, caller))
                if method == 'GET' and path == '/api/status' and not hasattr(h.workflow, '_gateway_get_direct'):
                    # PERF-02's source-native fixture implements only site/job
                    # query paths, though its product Fleet API has global Status.
                    # Adapt that fixture's idle Site projection for the UI producer.
                    with gateway.lock:
                        status, headers, raw = original(method, '/api/status?site=1', **kw)
                    snapshot = json.loads(raw)
                    first = snapshot['sites'][0]
                    snapshot['sites'] = [{**first, 'site_id': site,
                        'state': 'busy' if site in gateway.active else 'idle'}
                        for site in range(1, sites + 1)]
                    raw = json.dumps(snapshot).encode()
                else:
                    with gateway.lock:
                        status, headers, raw = original(method, path, **kw)
                if is_candidate and method == 'POST' and path == '/api/jobs':
                    # Match the product JobRegistry's bounded terminal window;
                    # pending disk receipts remain the authoritative fallback.
                    for old in list(gateway.jobs)[:-128]:
                        if store.evidence_acknowledged(old):
                            gateway.jobs.pop(old, None)
                if method == 'GET' and path.startswith('/api/status') and status == 200:
                    data = json.loads(raw)
                    if isinstance(data.get('job'), dict):
                        data['job'] = save_job(alias, data['job'])
                    if isinstance(data.get('terminal_evidence'), list):
                        pending = []
                        for job in data['terminal_evidence']:
                            full = save_job(alias, job)
                            if is_candidate and store.evidence_acknowledged(full['job_id']):
                                continue
                            pending.append(full)
                        data['terminal_evidence'] = pending
                    terminals = list(data.get('terminal_evidence', []))
                    if isinstance(data.get('job'), dict) and data['job'].get('state') in programming.JOB_TERMINAL:
                        terminals.append(data['job'])
                    for terminal in terminals:
                        terminal_seen[(alias, terminal['job_id'])] += 1
                        metrics['terminal_evidence_bytes'] += len(json.dumps(terminal).encode())
                    raw = json.dumps(data).encode()
                return status, headers, raw
            def recorded(method, path, transport=transport, alias=alias, **kw):
                try:
                    return transport(method, path, **kw)
                except Exception as exc:
                    # Preserve the cause the Manager judges as UNKNOWN/FAIL.
                    with guard:
                        transport_errors.append({'ppu': alias, 'method': method,
                            'path': path.split('?')[0], 'error': repr(exc), 'at_s': clock()})
                    raise
            gateway.relay = recorded
            base = h.workflow.gateway_client_factory(h.workflow.registry.record_by_alias(alias).endpoint, 5)
            base.endpoint = h.workflow.registry.record_by_alias(alias).endpoint
            base.relay = recorded
            old_resource = gateway.resource_for
            def resolve(*a, old_resource=old_resource, **kw):
                metrics['resource_identity_resolution_count'] += 1
                return old_resource(*a, **kw)
            gateway.resource_for = resolve
        # The production periodic producer exists for every comparison version.
        observer = FleetAggregator(ManagerConfig(poll_interval_s=0.02)) if is_candidate else None
        def refresh():
            def read(alias):
                endpoint = h.workflow.registry.record_by_alias(alias).endpoint
                def direct():
                    periodic.add((alias, 'fleet'))
                    read_method = getattr(h.workflow, '_gateway_get_direct', h.workflow._gateway_get)
                    return read_method(h.workflow.gateway_client_factory(endpoint, 5), '/api/status')
                return observer.observe_status(endpoint, direct) if observer else direct()
            with concurrent.futures.ThreadPoolExecutor(max_workers=ppus) as pool:
                list(pool.map(read, aliases))
            return {'ppus': []}
        poller = FleetPoller(type('Source', (), {'fleet_snapshot': lambda self: refresh()})(), 0.02)
        if observer:
            h.workflow.status_observer = observer
        submit = h.workflow._submit_once
        def ready_submit(run, plan, client):
            ready[(run.alias, run.site)] = clock()
            return submit(run, plan, client)
        h.workflow._submit_once = ready_submit
        verify = h.workflow._verify
        def verify_result(run, *a, **kw):
            # C's terminal evidence ACK runs at the end of verification, after
            # the Run is terminal: count only verifications that returned.
            with guard:
                stamps['verifying'] = stamps.get('verifying', 0) + 1
            try:
                result = verify(run, *a, **kw)
                with guard:
                    verified[(run.alias, run.receipt['job_id'])] = {
                        'outcome': run.outcome, 'safe_off': run.receipt['safe_off']}
                return result
            finally:
                with guard:
                    stamps['verifying'] -= 1
        h.workflow._verify = verify_result
        class TimedLock:
            def __init__(self, lock): self.lock = lock
            def acquire(self, *a, **kw):
                began = clock()
                acquired = self.lock.acquire(*a, **kw)
                metrics['journal_lock_wait_s'] += clock() - began
                return acquired
            def release(self): return self.lock.release()
            def __enter__(self): self.acquire(); return self
            def __exit__(self, *a): self.release()
            def __getattr__(self, key): return getattr(self.lock, key)
        for owner in (h.workflow, h.batches):
            owner._lock = TimedLock(owner._lock)
            write = owner._write_journal_locked
            path = getattr(owner, '_v2_path', None) or owner.journal_path
            def persist(write=write, path=path):
                began = clock()
                try: return write()
                finally:
                    metrics['journal_write_count'] += 1
                    metrics['journal_persistence_s'] += clock() - began
                    if path and path.exists(): metrics['journal_serialized_bytes'] += path.stat().st_size
            owner._write_journal_locked = persist
        encode = base64.b64encode
        def encoding(data, *a, **kw):
            if data == image(): metrics['image_encoding_count'] += 1
            return encode(data, *a, **kw)
        class Handler(BootstrapPlasmaManagerHandler):
            programming_workflow = h.workflow
            programming_batches = h.batches
            config = ManagerConfig()
            def log_message(self, *a): pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        poller.start()
        stop_maintenance = threading.Event()
        def periodic_maintenance():  # Runtime receipt_maintenance_interval_s = 60
            while not stop_maintenance.wait(60):
                for alias, store in stores.items():
                    if is_candidate:
                        with store_locks[alias]:
                            store.maintain_receipts()
        threading.Thread(target=periodic_maintenance, daemon=True).start()
        h.request = with_start(h.workflow, [one(alias, *range(1, sites + 1)) for alias in aliases],
                               repeat=cycles, replace_ic_before_next_cycle=False, retry_limit=0)
        metrics.clear()
        periodic.clear()
        base64.b64encode = encoding
        began, cpu = clock(), time.process_time()
        try:
            h.started = h.batches.start_batch(h.request)
            while True:
                started = clock()
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
                try:
                    conn.request('GET', '/api/programming/batches/' + h.started['batch']['batch_id'])
                    response = conn.getresponse()
                    if response.status != 200: raise RuntimeError('Manager GET HTTP ' + str(response.status))
                    response.read()
                    get_latencies.append(clock() - started)
                except Exception as exc:
                    metrics['manager_get_errors'] += 1
                    if isinstance(exc, TimeoutError): metrics['manager_get_timeouts'] += 1
                    errors.append({'error': str(exc), 'sent_at_s': started - began})
                finally: conn.close()
                rss_trace.append({'at_s': clock() - began, 'rss_kib': int(Path('/proc/self/statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE') // 1024})
                if h.done.is_set(): break
                if clock() - began > 300 + 20 * cycles: raise TimeoutError('benchmark watchdog')
                time.sleep(0.02)
            batch = h.finish()
            elapsed = clock() - began
            settle = clock()
            while stamps.get('verifying') and clock() - settle < 30:
                time.sleep(0.01)
            metrics['post_batch_verification_settle_s'] = clock() - settle
            metrics['batch_e2e_s'] = elapsed
            metrics['cpu_usage_percent'] = 100 * (time.process_time() - cpu) / elapsed
            metrics['first_job_start_s'] = (stamps['first'] or clock()) - began
            metrics['peak_actual_mock_job_concurrency'] = stamps['peak']
            metrics['job_throughput_per_s'] = len(verified) / elapsed
            expected = ppus * sites * cycles
            if (batch['outcome'] != 'PASS' or len(executions) != expected or len(verified) != expected
                    or any(v != {'outcome': 'PASS', 'safe_off': True} for v in verified.values())):
                result['batch_failure'] = {'outcome': batch['outcome'], 'units': [
                    {key: unit.get(key) for key in ('ppu_alias', 'site_id', 'outcome', 'reason')}
                    for unit in batch['units']], 'errors': [repr(e) for e in h.errors],
                    'executions': len(executions), 'verified': len(verified),
                    'verifying': stamps.get('verifying'), 'expected': expected}
                raise AssertionError('transaction safety/count/SAFE_OFF failed')
            result['safety'] = {'outcome': batch['outcome'], 'executions': len(executions),
                'verified_safe_off': len(verified), 'expected': expected, 'duplicate_execution': False,
                'blind_resubmit': False}
        except Exception as exc:
            result['failure'] = repr(exc)
            errors.extend(repr(e) for e in h.errors)
            for gateway in h.gateways.values():
                for event in gateway.release.values(): event.set()
            h.done.wait(10)
        finally:
            base64.b64encode = encode
            stop_maintenance.set()
            poller.stop(timeout_s=10)
            server.shutdown()
            server.server_close()
        metrics['status_producer_count'] = len(periodic)
        metrics['duplicate_terminal_evidence_count'] = sum(v - 1 for v in terminal_seen.values())
        metrics['rss_peak_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        metrics['rss_end_kib'] = rss_trace[-1]['rss_kib'] if rss_trace else 0
        metrics['manager_get_timeout_rate'] = metrics['manager_get_timeouts'] / max(1, len(get_latencies) + metrics['manager_get_timeouts'])
        metrics['manager_get_latency_median_s'] = statistics.median(get_latencies) if get_latencies else None
        metrics['jobs_per_command_mean'] = statistics.mean(command_sizes) if command_sizes else None
        metrics['dispatch_delay_median_s'] = statistics.median(dispatch_delays) if dispatch_delays else None
        metrics['gather_window_s'] = getattr(h.workflow, 'submission_gather_window_s', 0)
        metrics['ppu_receipt_storage_growth_bytes'] = size(folder / 'ppu-receipts')
        metrics['ppu_receipts_retained'] = len(list((folder / 'ppu-receipts').glob('*/**/result.json')))
        metrics['ppu_replay_tombstones'] = len(list((folder / 'ppu-receipts').glob('*/**/retired-receipt.json')))
        metrics['controller_history_growth_bytes'] = size(folder / 'programming-history')
        metrics['controller_cycle_history_bytes'] = sum(size(p) for p in folder.glob('*.cycles'))
        if errors and 'failure' not in result: result['failure'] = 'Manager GET or worker error'
        result.update(metrics=dict(metrics), commands=posts, jobs_per_command=command_sizes,
            dispatch_delays_s=dispatch_delays, manager_get_latencies_s=get_latencies,
            rss_trace=rss_trace, errors=errors, transport_errors=transport_errors)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'version': args.version, 'workload': args.workload, 'sample': args.sample,
                      'failure': result.get('failure'), 'metrics': result['metrics']}))
    return int(bool(result.get('failure')))

if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        import traceback
        flags = dict(zip(sys.argv[1::2], sys.argv[2::2]))
        if '--output' in flags:
            path = Path(flags['--output'])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'version': flags.get('--version'),
                'workload': flags.get('--workload'), 'sample': flags.get('--sample'),
                'failure': repr(exc), 'stage': 'setup or teardown'}, indent=2) + '\n')
        traceback.print_exc()
        raise SystemExit(1)
