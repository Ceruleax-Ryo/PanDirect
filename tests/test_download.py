import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import unittest
import zipfile
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('pandirect', Path(__file__).resolve().parents[1] / 'pandirect.py')
pd = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pd)
BLOCK = 4096
DATA = b'A' * BLOCK + b'B' * BLOCK + b'C' * 117


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, ConnectionAbortedError):
            pass  # Expected when a client rejects a response before reading its body.

    def do_GET(self):
        start, end = map(int, re.fullmatch(r'bytes=(\d+)-(\d+)', self.headers['Range']).groups())
        with self.server.guard:
            seq = len(self.server.seen)
            self.server.seen.append((self.path, start, end, self.client_address[1]))
        data = self.server.payload
        body = data[start:end + 1]
        if self.path == '/expired':
            barrier = getattr(self.server, 'expired_barrier', None)
            if barrier is not None:
                barrier.wait(timeout=3)
            self.send_response(403)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.path == '/ignore':
            body = data
            self.send_response(200)
        elif self.path == '/fail-later' and start >= BLOCK:
            self.send_response(503)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        else:
            self.send_response(206)
            range_start, range_end = start, end
            if self.path == '/wrong':
                range_start, range_end = 0, end - start
                body = data[:end - start + 1]
            self.send_header('Content-Range', f'bytes {range_start}-{range_end}/{len(data)}')
        if self.path == '/encoded':
            self.send_header('Content-Encoding', 'gzip')
        length = len(body) + (1 if self.path == '/wrong-length' else 0)
        self.send_header('Content-Length', str(length))
        self.end_headers()
        if self.path == '/interrupt-once' and seq == 0:
            self.wfile.write(body[:len(body)//2])
            self.wfile.flush()
            self.close_connection = True
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class DownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = Server(('127.0.0.1', 0), Handler)
        cls.server.guard = threading.Lock()
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / 'out.bin'
        self.server.seen = []
        self.server.expired_barrier = None
        self.server.payload = DATA
        self.logs = io.StringIO()
        self.diagnostics = io.StringIO()
        streams = contextlib.ExitStack()
        self.addCleanup(streams.close)
        streams.enter_context(contextlib.redirect_stdout(self.logs))
        streams.enter_context(contextlib.redirect_stderr(self.diagnostics))

    def run_download(self, path='/ok', **kw):
        return pd.download_parallel({'bduss': 'TEST_ONLY'},
            [f'http://127.0.0.1:{self.server.server_port}{path}'], len(self.server.payload),
            str(self.out), threads=kw.pop('threads', 1), chunk_size=BLOCK,
            source_id=kw.pop('source_id', 'fixture-v1'), max_attempts=kw.pop('max_attempts', 1), **kw)

    def test_selected_share_file_from_preview_to_disk(self):
        self.server.payload = b'A' * pd.CHUNK + DATA
        size = len(self.server.payload)
        node = f'http://127.0.0.1:{self.server.server_port}/ok'
        share_page = {"shareid": 10, "share_uk": 20, "currentSekey": "test%2Bfixture%3D",
                      "file_list": {"total": 1, "list": [
                          {"isdir": 1, "fs_id": 22, "path": "/folder"}]}}
        listing = {"errno": 0, "list": [
            {"isdir": 0, "fs_id": 23, "path": "/folder/file.bin", "size": size},
            {"isdir": 0, "fs_id": 24, "path": "/folder/skip.txt", "size": 12}]}
        transfer = {"errno": 0, "extra": {"list": [
            {"from_fs_id": 23, "to_fs_id": 55, "to": "/file.bin"}]}}
        metadata = {"errno": 0, "info": [{"fs_id": 55, "path": "/file.bin", "size": size,
                                         "md5": hashlib.md5(self.server.payload).hexdigest()}]}
        with contextlib.ExitStack() as patches:
            patches.enter_context(patch.object(pd, 'need_curl'))
            patches.enter_context(patch.object(pd, 'load_creds', return_value={'uid': 1, 'bduss': 'TEST_ONLY'}))
            patches.enter_context(patch.object(pd.Session, 'req', side_effect=[b'', json.dumps(share_page).encode()]))
            responses = [listing, transfer, metadata, {'urls': [{'url': node}]}]
            api = patches.enter_context(patch.object(pd, 'http', side_effect=[json.dumps(x).encode() for x in responses]))
            code = pd.main(['get', 'https://pan.baidu.com/s/example', '--select', '23',
                            '-o', self.tmp.name, '--json'])
        self.assertEqual(code, 0, self.logs.getvalue())
        result = json.loads(self.logs.getvalue())['results'][0]
        self.assertIn('sekey=test%2Bfixture%3D', api.call_args_list[1].args[0])
        self.assertIn('fsidlist=%5B23%5D', api.call_args_list[1].kwargs['post'])
        self.assertEqual(result['status'], 'saved')
        self.assertEqual(result['stats']['requests'], 2)
        self.assertEqual(result['transferred_to'], '/file.bin')
        target = Path(self.tmp.name) / 'folder' / 'file.bin'
        self.assertEqual(Path(result['output']).resolve(), target.resolve())
        self.assertEqual(target.read_bytes(), self.server.payload)
        self.assertFalse((target.parent / 'skip.txt').exists())
        self.assertIn('100.0%', self.diagnostics.getvalue())
        self.assertIn('MD5 verified', self.diagnostics.getvalue())

    def test_exact_ranges_and_keepalive(self):
        stats = self.run_download()
        self.assertEqual(self.out.read_bytes(), DATA)
        self.assertEqual(stats['bytes_downloaded'], len(DATA))
        self.assertEqual(stats['requests'], 3)
        self.assertEqual(stats['connections'], 1)
        self.assertEqual(len({r[3] for r in self.server.seen}), 1)
        self.assertFalse(Path(str(self.out) + '.pandirect').exists())

    def test_fresh_connection_control(self):
        stats = self.run_download(reuse_connections=False)
        self.assertEqual(stats['connections'], 3)
        self.assertEqual(len({r[3] for r in self.server.seen}), 3)

    def test_parallel_tail(self):
        self.run_download(threads=3)
        self.assertEqual(self.out.read_bytes(), DATA)

    def test_reject_ignored_range(self):
        with self.assertRaisesRegex(RuntimeError, 'expected HTTP 206'):
            self.run_download('/ignore')
        self.assertFalse(self.out.exists())

    def test_reject_wrong_range(self):
        with self.assertRaisesRegex(RuntimeError, 'Content-Range'):
            self.run_download('/wrong')
        self.assertFalse(self.out.exists())

    def test_reject_encoding(self):
        with self.assertRaisesRegex(RuntimeError, 'encoded response'):
            self.run_download('/encoded')

    def test_reject_wrong_length(self):
        with self.assertRaisesRegex(RuntimeError, 'Content-Length'):
            self.run_download('/wrong-length')

    def test_interrupted_response_continues_at_exact_offset(self):
        stats = self.run_download('/interrupt-once', max_attempts=2)
        self.assertEqual(self.out.read_bytes(), DATA)
        self.assertEqual(self.server.seen[1][1], BLOCK // 2)
        self.assertEqual(stats['bytes_received'], len(DATA))
        self.assertEqual(stats['bytes_downloaded'], len(DATA))
        self.assertEqual(stats['retries'], 1)

    def test_resume_verified_chunks_after_failure(self):
        with self.assertRaises(RuntimeError):
            self.run_download('/fail-later')
        self.assertFalse(self.out.exists())
        self.server.seen = []
        stats = self.run_download()
        self.assertEqual(self.out.read_bytes(), DATA)
        self.assertEqual(stats['bytes_resumed'], BLOCK)
        self.assertEqual(stats['bytes_downloaded'], len(DATA) - BLOCK)
        self.assertEqual([r[1] for r in self.server.seen], [BLOCK, 2 * BLOCK])

    def test_progress_appends_one_record_per_chunk_and_ignores_torn_tail(self):
        cache = Path(str(self.out) + '.pandirect')
        with patch.object(pd, '_write_json_atomic', wraps=pd._write_json_atomic) as checkpoint:
            with self.assertRaisesRegex(RuntimeError, 'MD5'):
                self.run_download(threads=3, expected_md5='0' * 32)
            self.assertEqual(checkpoint.call_count, 1)
        journal = cache / 'chunks.log'
        records = journal.read_bytes().splitlines(keepends=True)
        self.assertEqual(len(records), 3)
        self.assertTrue(all(len(line) == 67 for line in records))
        torn = int(records[-1].split(b':')[0])
        journal.write_bytes(b''.join(records)[:-1])
        self.server.seen = []
        self.run_download()
        self.assertEqual([r[1] for r in self.server.seen], [torn * BLOCK])
        self.assertEqual(self.out.read_bytes(), DATA)

    def test_resume_legacy_snapshot_and_checkpoint_after_second_failure(self):
        cache = Path(str(self.out) + '.pandirect')
        cache.mkdir()
        first = DATA[:BLOCK]
        (cache / 'c_0').write_bytes(first)
        legacy = dict(version=1, identity=hashlib.sha256(b'fixture-v1').hexdigest(),
                      total=len(DATA), chunk_size=BLOCK, completed={'0': hashlib.sha256(first).hexdigest()})
        (cache / 'progress.json').write_text(json.dumps(legacy), encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'MD5'):
            self.run_download(expected_md5='0' * 32)
        self.assertEqual([r[1] for r in self.server.seen], [BLOCK, 2 * BLOCK])
        self.server.seen = []
        with self.assertRaisesRegex(RuntimeError, 'MD5'):
            self.run_download(expected_md5='0' * 32)
        self.assertEqual((cache / 'chunks.log').read_bytes(), b'')
        self.assertEqual(self.run_download()['bytes_resumed'], len(DATA))
        self.assertEqual(self.server.seen, [])

    def test_orphan_journal_does_not_authorize_resume(self):
        with self.assertRaises(RuntimeError):
            self.run_download('/fail-later')
        (Path(str(self.out) + '.pandirect') / 'progress.json').unlink()
        with self.assertRaisesRegex(RuntimeError, 'missing resume metadata'):
            self.run_download(source_id='other')

    def test_changed_identity_cannot_reuse_cache(self):
        with self.assertRaises(RuntimeError):
            self.run_download('/fail-later')
        with self.assertRaisesRegex(RuntimeError, 'another file'):
            self.run_download(source_id='fixture-v2')

    def test_corrupt_cached_chunk_is_downloaded_again(self):
        with self.assertRaises(RuntimeError):
            self.run_download('/fail-later')
        chunk = Path(str(self.out) + '.pandirect') / 'c_0'
        chunk.write_bytes(b'x' * BLOCK)
        self.server.seen = []
        stats = self.run_download()
        self.assertEqual(stats['bytes_resumed'], 0)
        self.assertEqual(self.out.read_bytes(), DATA)

    def test_md5_mismatch_not_published(self):
        with self.assertRaisesRegex(RuntimeError, 'MD5'):
            self.run_download(expected_md5='0' * 32)
        self.assertFalse(self.out.exists())

    def test_md5_match(self):
        self.run_download(expected_md5=hashlib.md5(DATA).hexdigest())
        self.assertEqual(self.out.read_bytes(), DATA)

    def test_zero_bytes(self):
        self.server.payload = b''
        stats = self.run_download()
        self.assertEqual(self.out.read_bytes(), b'')
        self.assertEqual(stats['requests'], 0)

    @unittest.skipUnless(pd.shutil.which(pd.CURL), 'curl unavailable')
    def test_curl_validated_ranges(self):
        self.run_download(backend='curl')
        self.assertEqual(self.out.read_bytes(), DATA)

    @unittest.skipUnless(pd.shutil.which(pd.CURL), 'curl unavailable')
    def test_curl_rejects_ignored_range(self):
        with self.assertRaises(RuntimeError):
            self.run_download('/ignore', backend='curl')
        self.assertFalse(self.out.exists())

    def test_invalid_zip_fails(self):
        self.server.payload = b'PK\x03\x04invalid'
        with self.assertRaisesRegex(RuntimeError, 'ZIP validation failed'):
            self.run_download()
        self.assertFalse(self.out.exists())

    def test_zip_crc_checked(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            z.writestr('test.txt', DATA)
        self.server.payload = buf.getvalue()
        self.run_download()
        self.assertIn('zip CRC check OK', self.logs.getvalue())

    def test_zip_crc_corruption_fails(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            z.writestr('test.txt', DATA)
        corrupt = bytearray(buf.getvalue())
        corrupt[30 + len('test.txt') + 3] ^= 1
        self.server.payload = bytes(corrupt)
        with self.assertRaisesRegex(RuntimeError, 'ZIP CRC'):
            self.run_download()
        self.assertFalse(self.out.exists())

    def test_deflate_corruption_fails_cleanly(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr('test.txt', DATA)
        corrupt = bytearray(buf.getvalue())
        corrupt[30 + len('test.txt')] = 255
        self.server.payload = bytes(corrupt)
        with self.assertRaisesRegex(RuntimeError, 'ZIP'):
            self.run_download()
        self.assertFalse(self.out.exists())

    def test_cookie_httponly(self):
        jar = Path(self.tmp.name) / 'cookies'
        jar.write_text('#HttpOnly_.baidu.com\tTRUE\t/\tTRUE\t0\tBDCLND\ttest\n', encoding='utf-8')
        self.assertEqual(pd.cookie_from_jar(str(jar), 'BDCLND'), 'test')

    def test_existing_output_is_never_overwritten(self):
        self.out.write_bytes(b'existing user file')
        with self.assertRaisesRegex(RuntimeError, 'already exists'):
            self.run_download()
        self.assertEqual(self.out.read_bytes(), b'existing user file')
        self.assertEqual(self.server.seen, [])

    def test_same_output_locked(self):
        lock = Path(self.tmp.name) / 'lock'
        with pd.DownloadLock(str(lock)):
            with self.assertRaisesRegex(RuntimeError, 'another download'):
                with pd.DownloadLock(str(lock)):
                    self.fail('acquired concurrent lock')
        with pd.DownloadLock(str(lock)):
            pass

    def test_expired_urls_refresh_once_for_concurrent_workers(self):
        self.server.expired_barrier = threading.Barrier(3)
        calls = []
        def refresh():
            calls.append(True)
            return [f'http://127.0.0.1:{self.server.server_port}/ok']
        stats = self.run_download('/expired', threads=3, max_attempts=2, refresh_urls=refresh)
        self.assertEqual(self.out.read_bytes(), DATA)
        self.assertEqual(len(calls), 1)
        self.assertEqual(stats['url_refreshes'], 1)
        self.assertEqual(stats['requests'], 6)

    def test_refresh_budget_resets_only_after_progress(self):
        fetch = pd.HTTPRangeClient.fetch
        seen = set()

        def expire_once(client, url, start, *args):
            if start not in seen:
                seen.add(start)
                raise pd.RangeHTTPError(403)
            return fetch(client, url, start, *args)

        with patch.object(pd.HTTPRangeClient, 'fetch', expire_once):
            stats = self.run_download(max_attempts=2, refresh_urls=lambda: [
                f'http://127.0.0.1:{self.server.server_port}/ok'])
        self.assertEqual(stats['url_refreshes'], 3)
        self.assertEqual(self.out.read_bytes(), DATA)

    def test_url_refresh_is_bounded(self):
        calls = []
        def refresh():
            calls.append(True)
            return [f'http://127.0.0.1:{self.server.server_port}/expired']
        with self.assertRaisesRegex(RuntimeError, 'HTTP 206'):
            self.run_download('/expired', max_attempts=4, refresh_urls=refresh)
        self.assertEqual(len(calls), 2)
        self.assertFalse(self.out.exists())

    def test_metadata_poll_is_limited_to_empty_post_transfer_results(self):
        empty = b'{"errno":0,"info":[]}'
        ready = b'{"errno":0,"info":[{"size":3,"fs_id":5}]}'
        creds = {'bduss': 'TEST_ONLY'}
        with patch.object(pd, 'http', side_effect=[empty, empty, ready]) as api, patch.object(pd.time, 'sleep') as sleep:
            self.assertEqual(pd.own_file_metadata(creds, '/new', after_transfer=True)['fs_id'], 5)
            self.assertEqual(api.call_count, 3)
            self.assertEqual(sleep.call_count, 2)
        for response, transferred, calls in [(empty, False, 1), (empty, True, 3), (b'{"errno":12}', True, 1)]:
            with patch.object(pd, 'http', return_value=response) as api, patch.object(pd.time, 'sleep'):
                with self.assertRaises(pd.CliError):
                    pd.own_file_metadata(creds, '/new', after_transfer=transferred)
                self.assertEqual(api.call_count, calls)

    def test_refresh_cannot_mix_changed_remote_file(self):
        meta = {'fs_id': 1, 'path': '/file', 'size': len(DATA), 'server_mtime': 1, 'md5': 'a' * 32}
        changed = dict(meta, server_mtime=2)
        def request_refresh(*args, **kwargs):
            kwargs['refresh_urls']()
        with patch.object(pd, 'download_parallel', side_effect=request_refresh), patch.object(pd, 'own_file_metadata', return_value=changed), patch.object(pd, 'locatedownload') as locate:
            with self.assertRaisesRegex(RuntimeError, 'remote file changed'):
                pd.fetch_one({'uid': 1, 'bduss': 'TEST_ONLY'}, ['https://unused'], len(DATA), str(self.out), 1, False, metadata=meta)
        locate.assert_not_called()

    def test_proxy_is_not_silently_bypassed(self):
        with patch.object(pd, 'getproxies', return_value={'all': 'http://not-used.invalid'}), patch.object(pd, 'proxy_bypass', return_value=False):
            with self.assertRaisesRegex(RuntimeError, '--backend curl'):
                self.run_download()
        self.assertEqual(self.server.seen, [])

    def test_redirect_trust(self):
        self.assertTrue(pd._trusted_redirect('https://a.baidupcs.com/x', 'https://b.baidupcs.com/y'))
        self.assertFalse(pd._trusted_redirect('https://a.baidupcs.com/x', 'http://a.baidupcs.com/y'))
        self.assertFalse(pd._trusted_redirect('https://a.baidupcs.com/x', 'https://baidupcs.com.evil.test/y'))


class CredentialHygieneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_config, self.old_cred = pd.CONFIG_DIR, pd.CRED_FILE
        pd.CONFIG_DIR = self.tmp.name
        pd.CRED_FILE = str(Path(self.tmp.name) / 'credentials.json')

    def tearDown(self):
        pd.CONFIG_DIR, pd.CRED_FILE = self.old_config, self.old_cred

    def test_login_submits_code_on_stdin_and_does_not_store_response(self):
        jar = Path(self.tmp.name) / 'login.jar'
        jar.touch()
        with patch.object(pd.subprocess, 'run') as run:
            run.return_value.stdout = b'Set-Cookie: BDUSS=X; secure\r\nSet-Cookie: STOKEN=Y; secure\r\n'
            result = pd.submit_sms(pd.Session(str(jar)), '123', '654321', 'fixture', 'GID')
        self.assertEqual(result, ('X', 'Y'))
        cmd = run.call_args.args[0]
        self.assertNotIn('654321', ' '.join(cmd))
        self.assertIn(b'password=654321', run.call_args.kwargs['input'])
        self.assertEqual(cmd[cmd.index('-D') + 1], '-')
        self.assertNotIn('-c', cmd)
        self.assertFalse(jar.exists())

    def test_rejected_code_keeps_original_jar(self):
        jar = Path(self.tmp.name) / 'login.jar'
        jar.touch()
        with patch.object(pd.subprocess, 'run') as run, self.assertRaises(pd.CliError):
            run.return_value.stdout = b'HTTP/1.1 200 OK\r\n'
            pd.submit_sms(pd.Session(str(jar)), '123', '000000', 'fixture', 'GID')
        self.assertTrue(jar.exists())

    def test_login_from_stdin(self):
        pending = Path(self.tmp.name) / 'pending.json'
        pending.write_text(json.dumps(dict(phone='123', ts=pd.time.time(), token='test', gid='test')))
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(pd, 'PENDING_FILE', str(pending)))
            stack.enter_context(patch.object(pd.sys, 'stdin', io.StringIO('654321\n')))
            stack.enter_context(patch.object(pd, 'need_curl'))
            stack.enter_context(patch.object(pd, 'get_uid', return_value=1))
            submit = stack.enter_context(patch.object(pd, 'submit_sms', return_value=('X', 'Y')))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(pd.main(['login', '--phone', '123', '--code', '-']), 0)
            self.assertEqual(submit.call_args.args[2], '654321')
        self.assertFalse(pending.exists())

    def test_save_creds_writes_private_file(self):
        pd.save_creds({'bduss': 'X', 'uid': 1})
        with open(pd.CRED_FILE, encoding='utf-8') as f:
            self.assertEqual(json.load(f), {'bduss': 'X', 'uid': 1})
        if os.name == 'posix':
            import stat
            self.assertEqual(stat.S_IMODE(os.stat(pd.CRED_FILE).st_mode), 0o600)
            os.chmod(pd.CRED_FILE, 0o644)  # a file left permissive by v1.0.0
            pd.save_creds({'bduss': 'Y'})
            self.assertEqual(stat.S_IMODE(os.stat(pd.CRED_FILE).st_mode), 0o600)


if __name__ == '__main__':
    unittest.main()
