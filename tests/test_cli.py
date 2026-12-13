import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pandirect as pd


SHARE = 'https://pan.baidu.com/s/example'
LARGE_ID = 9007199254740993


def entry(key, path, folder=False):
    return dict(fs_id=key, path=path, server_filename=path.split('/')[-1],
                isdir=int(folder), size=0 if folder else 100)


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name).resolve() / 'output'
        self.creds = self.replace(pd, 'load_creds', return_value={'uid': 1, 'bduss': 'TEST_ONLY'})
        self.replace(pd, 'need_curl')
        self.replace(pd, 'resolve_share', return_value={
            'shareid': '10', 'uk': '20', 'sekey': 'test', 'referer': SHARE,
        })
        self.http = self.replace(pd, 'http')
        self.transfer = self.replace(pd, 'transfer')
        self.meta = self.replace(pd, 'own_file_metadata')
        self.locate = self.replace(pd, 'locatedownload', return_value=['https://unused.invalid'])
        self.fetch = self.replace(pd, 'fetch_one', return_value={'requests': 1})
        self.prompt = self.replace('builtins', 'input', side_effect=AssertionError('unexpected prompt'))
        self.replace(pd.sys.stdin, 'isatty', return_value=True)
        self.root = [entry(11, '/docs', True), entry(12, '/cover.png')]
        self.inner = [entry(LARGE_ID, '/docs/book.pdf'), entry(13, '/docs/notes.txt')]
        self.http.side_effect = self.listing

    def replace(self, target, name, **options):
        manager = patch(target + '.' + name, **options) if isinstance(target, str) else patch.object(target, name, **options)
        self.addCleanup(manager.stop)
        return manager.start()

    def listing(self, url, **kwargs):
        query = parse_qs(urlsplit(url).query)
        nodes = self.inner if query.get('dir') == ['/docs'] else self.root
        return json.dumps({'errno': 0, 'list': nodes}).encode()

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = pd.main(list(args))
        self.stderr = stderr.getvalue()
        return code, stdout.getvalue()

    def report(self, code, *args):
        actual, text = self.invoke(*args, '--json')
        self.assertEqual(actual, code, text)
        obj = json.loads(text)
        self.assertEqual(obj['code'], code)
        self.assertEqual(obj['ok'], code == 0)
        self.assertNotIn('TEST_ONLY', text)
        return obj

    def test_recursive_preview_with_filters(self):
        report = self.report(0, 'get', SHARE, '--list', '--include', '*.pdf', '--include', '*.txt',
                             '--exclude', 'docs/n*', '-o', str(self.out))
        self.assertEqual(report['files'], [{'id': str(LARGE_ID), 'path': 'docs/book.pdf', 'size': 100}])
        self.assertEqual(report['bytes'], 100)
        self.assertTrue(report['requires_selection'])
        self.assertFalse(self.out.exists())
        self.transfer.assert_not_called()
        self.locate.assert_not_called()
        self.assertIn('root=1', self.http.call_args_list[0].args[0])
        self.assertIn('dir=%2Fdocs', self.http.call_args_list[1].args[0])

    def test_interactive_default_is_english_and_cancel_is_safe(self):
        self.prompt.side_effect = ['0', '1,2-3', '']
        code, text = self.invoke('get', SHARE, '-o', str(self.out))
        self.assertEqual(code, 4)
        self.assertIn('docs/book.pdf', text)
        self.assertIn('Select numbers', self.prompt.call_args_list[0].args[0])
        self.assertIn('transfer to / and download 3', self.prompt.call_args.args[0])
        self.assertFalse(self.out.exists())
        self.transfer.assert_not_called()

    def test_explicit_prompt_language_and_eof(self):
        self.prompt.side_effect = EOFError
        self.assertEqual(self.invoke('get', SHARE, '--lang', 'zh')[0], 4)
        self.assertIn('all', self.prompt.call_args.args[0])
        self.assertNotIn('Select numbers', self.prompt.call_args.args[0])
        self.transfer.assert_not_called()

    def test_selection_required_after_filtering_to_one(self):
        report = self.report(4, 'get', SHARE, '--include', '*.png')
        self.assertEqual(report['status'], 'selection_required')
        self.assertEqual(report['count'], 1)
        self.assertEqual(self.invoke('get', SHARE, '--non-interactive')[0], 4)
        self.transfer.assert_not_called()

    def test_empty_and_stale_selection_do_not_transfer(self):
        self.report(2, 'get', SHARE, '--select', '12,999')
        self.report(2, 'get', SHARE, '--select', '')
        self.report(4, 'get', SHARE, '--all', '--include', '*.nope')
        self.transfer.assert_not_called()

    def test_confirmed_subset_preserves_subdirectory(self):
        self.prompt.side_effect = ['2,2', 'y']
        self.transfer.return_value = [{'from_fs_id': str(LARGE_ID), 'to': '/book.pdf', 'to_fs_id': 66}]
        self.meta.return_value = entry(66, '/book.pdf')
        code, _ = self.invoke('get', SHARE, '-o', str(self.out))
        self.assertEqual(code, 0, self.stderr)
        self.assertEqual(self.transfer.call_args.args[2], [LARGE_ID])
        self.assertEqual(Path(self.fetch.call_args.args[3]), self.out / 'docs' / 'book.pdf')

    def test_existing_copy_uses_content_id_and_skips_transfer(self):
        content = 'a' * 9 + 't' + 'b' * 22
        self.root = [dict(entry(12, '/cover.png'), md5=content)]
        remote = dict(entry(88, '/我的资源/cover.png'), md5=content)
        with patch.object(pd, 'file_metas', return_value={'errno': 12, 'info': [{'errno': -9}, remote]}):
            result = self.report(0, 'get', SHARE, '-o', str(self.out))['results'][0]
        self.assertEqual(result['reused_from'], remote['path'])
        self.assertNotIn('transferred_to', result)
        self.transfer.assert_not_called()
        self.assertEqual(self.locate.call_args.args[1], remote['path'])

    def test_resume_prefers_exact_numbered_copy(self):
        original = dict(entry(55, '/dest/cover.png'), md5='a' * 32)
        numbered = dict(entry(56, '/dest/cover(1).png'), md5=original['md5'])
        self.root = [dict(entry(12, '/cover.png'), md5=original['md5'])]
        cache = self.out / 'cover.png.pandirect'
        cache.mkdir(parents=True)
        identity = hashlib.sha256(pd.file_identity(self.creds.return_value, numbered).encode()).hexdigest()
        (cache / 'progress.json').write_text(json.dumps({'identity': identity}))
        self.meta.return_value = numbered
        self.http.side_effect = [json.dumps({'errno': 0, 'list': entries}).encode() for entries in
                                 [self.root, [original, numbered]]]
        with patch.object(pd, 'file_metas', return_value={'errno': 0, 'info': [original]}):
            result = self.report(0, 'get', SHARE, '--dest', '/dest', '-o', str(self.out))['results'][0]
        self.assertEqual(result['reused_from'], numbered['path'])
        self.assertEqual(Path(result['output']), self.out / 'cover.png')
        self.transfer.assert_not_called()

    def test_lookup_errors_do_not_create_copies(self):
        self.root = [dict(entry(12, '/cover.png'), md5='a' * 32)]
        for data in ({'errno': 12}, {'errno': 0, 'info': [{}, {}]}, {'errno': 12, 'info': [{'errno': -9}]}):
            with patch.object(pd, 'file_metas', return_value=data):
                self.report(1, 'get', SHARE, '-o', str(self.out))
        self.transfer.assert_not_called()

    def test_cache_mismatch_does_not_retransfer(self):
        self.root = [dict(entry(12, '/cover.png'), md5='a' * 32)]
        cache = self.out / 'cover.png.pandirect'
        cache.mkdir(parents=True)
        (cache / 'progress.json').write_text(json.dumps({'identity': 'stale'}))
        with patch.object(pd, 'file_metas', return_value={'errno': 12, 'info': [{'errno': -9}]}):
            self.report(1, 'get', SHARE, '--dest', '/dest', '-o', str(self.out))
        self.transfer.assert_not_called()

    def test_name_and_size_alone_are_insufficient_for_reuse(self):
        original = dict(entry(55, '/dest/cover.png'), md5='b' * 32)
        item = dict(pd.file_entry(original, 'cover.png'), content_id='a' * 32)
        with patch.object(pd, 'file_metas', return_value={'errno': 0, 'info': [original]}), \
                patch.object(pd, 'list_directory', return_value=[original]):
            self.assertIsNone(pd.existing_copy(self.creds.return_value, item, '/dest', None))

    def test_selection_uses_id_and_rechecks_file(self):
        self.transfer.return_value = [{'from_fs_id': 12, 'to': '/cover.png', 'to_fs_id': 42}]
        self.meta.return_value = entry(43, '/cover.png')
        result = self.report(1, 'get', SHARE, '--select', '12')['results'][0]
        self.assertEqual(result['transferred_to'], '/cover.png')
        self.assertIn('changed', result['error'])
        self.locate.assert_not_called()

    def test_own_directory_pagination_and_partial_failure(self):
        self.meta.side_effect = [entry(11, '/docs', True), self.inner[0], self.inner[1]]
        self.http.side_effect = [json.dumps({'errno': 0, 'list': [item], 'has_more': int(i == 0)}).encode()
                                 for i, item in enumerate(self.inner)]
        self.fetch.side_effect = [RuntimeError('interrupted'), {'requests': 1}]
        result = self.report(5, 'get', '--path', '/docs/', '--all', '-o', str(self.out))
        self.assertEqual(result['failed'], 1)
        self.assertEqual([r['status'] for r in result['results']], ['failed', 'saved'])
        self.assertIn('/api/list?', self.http.call_args.args[0])
        self.assertIn('page=2', self.http.call_args.args[0])
        self.assertEqual(self.locate.call_args.args[1], '/docs/notes.txt')
        self.transfer.assert_not_called()

    def test_one_item_folder_still_requires_selection(self):
        self.meta.return_value = entry(11, '/docs', True)
        self.inner = self.inner[:1]
        self.assertEqual(self.report(4, 'get', '--path', '/docs')['count'], 1)
        self.fetch.assert_not_called()

    def test_own_file_list_and_direct_download(self):
        self.meta.return_value = entry(12, '/cover.png')
        self.assertFalse(self.report(0, 'get', '--path', '/cover.png', '--list')['requires_selection'])
        self.locate.assert_not_called()
        self.report(0, 'get', '--path', '/cover.png')
        self.fetch.assert_called_once()
        self.http.assert_not_called()

    def test_no_partial_listing_after_pagination_error(self):
        self.http.side_effect = [b'{"errno":0,"has_more":1,"list":[{"fs_id":1,"isdir":0,"size":1,"path":"/x"}]}',
                                 b'{"errno":1}']
        self.report(1, 'get', SHARE, '--all')
        self.transfer.assert_not_called()

    def test_repeated_page_aborts(self):
        with patch.object(pd, 'PAGE_SIZE', 2):
            self.report(1, 'get', SHARE, '--all')
        self.assertEqual(self.http.call_count, 2)
        self.transfer.assert_not_called()

    def test_bad_arguments_and_missing_login(self):
        self.report(2, 'get', SHARE, '--select', '12', '--all')
        self.report(2, 'get', SHARE, '--print-urls')
        self.report(2, 'get', SHARE, '--path', '/docs')
        self.report(2, 'get', '--path', 'relative')
        self.creds.return_value = None
        self.report(3, 'whoami')
        self.report(3, 'get', SHARE)

    def test_clipboard_safe_json_session_summary(self):
        self.http.side_effect = None
        self.http.return_value = b'{"errno":0,"name":"private"}'
        self.assertEqual(self.report(0, 'whoami'), {'ok': True, 'code': 0, 'status': 'valid', 'uid': '1'})

    def test_untrusted_path_segments(self):
        for name in ('..', '../outside', 'a/b', 'C:\\bad', 'bad\nname'):
            self.root = [dict(entry(20, '/file'), server_filename=name)]
            self.report(1, 'get', SHARE, '--all')
        self.transfer.assert_not_called()

    def test_progress_uses_only_new_data_for_speed(self):
        line = pd.progress_line(768, 1024, 512, 2, 1)
        self.assertIn('75.0%', line)
        self.assertIn('128.0 B/s', line)
        self.assertIn('ETA 00:00:02', line)
        self.assertIn('100.0%', pd.progress_line(0, 0, 0, 0, 0))

    def test_embedded_list_must_be_complete(self):
        html = 'var data = {"file_list": {"total": 1, "list": [{"fs_id":1}]}};'
        self.assertEqual(pd.embedded_root(html), [{'fs_id': 1}])
        self.assertIsNone(pd.embedded_root(html.replace('total": 1', 'total": 2')))
