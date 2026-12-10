#!/usr/bin/env python3
"""Bounded, sequential benchmarks against one own-netdisk file; never logs credentials/URLs."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import time

spec = importlib.util.spec_from_file_location('pandirect', Path(__file__).resolve().parents[1] / 'pandirect.py')
pd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pd)


def measure(creds, urls, total, *, sample_bytes, threads, reuse, offset, chunk_size, max_seconds=30):
    chunks = (sample_bytes + chunk_size - 1) // chunk_size
    results = [None] * chunks
    counters = []
    stop = threading.Event()
    started = time.monotonic()
    timer = threading.Timer(max_seconds, stop.set)
    timer.daemon = True
    timer.start()
    received = []
    errors = []
    with tempfile.TemporaryDirectory(prefix='pandirect_benchmark_') as tmp:
        def worker(worker_id):
            client = pd.HTTPRangeClient(creds, reuse=reuse, timeout=5)
            try:
                for i in range(worker_id, chunks, threads):
                    if stop.is_set():
                        break
                    start = offset + i * chunk_size
                    end = min(offset + sample_bytes, start + chunk_size) - 1
                    path = Path(tmp) / str(i)
                    try:
                        client.fetch(urls[worker_id % len(urls)], start, end, total, str(path), stop)
                    except (pd.RangeError, OSError, pd.http_client.HTTPException) as exc:
                        errors.append({"worker": worker_id, "type": type(exc).__name__,
                                       "deadline_reached": stop.is_set(),
                                       "message": str(exc) if isinstance(exc, pd.RangeError) else type(exc).__name__})
                        break
                    finally:
                        received.append(path.stat().st_size if path.exists() else 0)
                    if path.stat().st_size != end - start + 1:
                        raise RuntimeError('invalid sample length')
                    results[i] = pd._file_hash(str(path))
            finally:
                client.close()
                counters.append((client.requests, client.connections))
        try:
            with ThreadPoolExecutor(max_workers=threads) as pool:
                list(pool.map(worker, range(min(threads, chunks))))
        finally:
            timer.cancel()
        elapsed = time.monotonic() - started
    return {'threads': threads, 'active_workers': min(threads, chunks), 'reuse': reuse,
            'bytes': sum(received), 'requested_bytes': sample_bytes, 'complete': all(results),
            'chunk_size': chunk_size, 'seconds': round(elapsed, 4),
            'mib_per_second': round(sum(received) / elapsed / 1048576, 4),
            'requests': sum(c[0] for c in counters), 'connections': sum(c[1] for c in counters),
            'errors': errors,
            'sample_digest': hashlib.sha256(''.join(results).encode()).hexdigest() if all(results) else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--path', required=True, help='path to one file in your own netdisk')
    parser.add_argument('--sample-mib', type=int, default=16)
    parser.add_argument('--rounds', type=int, default=2)
    parser.add_argument('--chunk-kib', type=int, default=1024)
    parser.add_argument('--max-seconds', type=int, default=30)
    parser.add_argument('--json', required=True)
    args = parser.parse_args()
    if not 1 <= args.sample_mib <= 64 or not 1 <= args.rounds <= 3 or not 64 <= args.chunk_kib <= 8192 or not 5 <= args.max_seconds <= 60:
        parser.error('sample-mib: 1..64; rounds: 1..3; chunk-kib: 64..8192; max-seconds: 5..60')
    creds = pd.load_creds()
    if not creds:
        parser.error('login is required')
    meta = pd.own_file_metadata(creds, args.path)
    urls = pd.locatedownload(creds, args.path)
    size = meta['size']
    offset = min(8 * 1048576, size // 4)
    sample = min(args.sample_mib * 1048576, size - offset)
    if sample <= 0:
        parser.error('file must not be empty')
    report = {'file_bytes': size, 'node_count': len(urls), 'sample_bytes': sample,
              'offset': offset, 'measurements': [],
              'note': 'Fresh means Python HTTP with a new connection for each range, not original curl. '
                      'Identical ranges are reused; cache effects and test order may affect throughput.'}
    cases = [(4, False), (4, True), (1, True), (8, True)]
    target = Path(args.json)
    target.parent.mkdir(parents=True, exist_ok=True)
    for round_index in range(args.rounds):
        for threads, reuse in (cases if round_index % 2 == 0 else list(reversed(cases))):
            try:
                result = measure(creds, urls, size, sample_bytes=sample, threads=threads,
                                 reuse=reuse, offset=offset, chunk_size=args.chunk_kib * 1024, max_seconds=args.max_seconds)
                result['round'] = round_index + 1
                report['measurements'].append(result)
                hashes = {r['sample_digest'] for r in report['measurements'] if r['complete']}
                if len(hashes) > 1:
                    raise RuntimeError('sample contents differ between configurations')
                print(json.dumps(result), flush=True)
                target.write_text(json.dumps(report, indent=2), encoding='utf-8')
            except Exception as exc:
                report['error_type'] = type(exc).__name__
                target.write_text(json.dumps(report, indent=2), encoding='utf-8')
                raise SystemExit('benchmark stopped: ' + type(exc).__name__) from None
    report['sample_contents_consistent'] = True if (len(hashes) == 1 and all(r['complete'] for r in report['measurements'])) else None
    target.write_text(json.dumps(report, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
