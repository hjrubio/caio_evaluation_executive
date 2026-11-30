"""Confinement regressions for submitted document trees.

A project directory is untrusted input. These tests plant symbolic links inside
that directory and run the documented ingestion, inventory, and context-gate
commands. They fail while those commands follow a link to a file outside the
directory. They also replace a regular file with a link after a name-based
check and before a later open that walks the path again; an open that does not
follow the final component (O_NOFOLLOW, or an already-opened fd) must not
observe the replacement.

The suite is expected to fail until those reads are confined.
"""
import hashlib
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MARKER = 'OUTSIDE_FILE_MARKER_NOT_A_SECRET'
INSIDE = 'INSIDE_OK_DOCUMENT'
ORIGINAL_ATIME_NS = 1_000_000_000
INGEST_EXTS = (
    '.doc', '.docx', '.gdoc', '.pdf', '.pptx', '.ppt', '.xls', '.xlsx',
    '.csv', '.tsv', '.txt', '.md', '.png', '.jpg', '.jpeg', '.webp', '.gif',
    '.bmp', '.tiff', '.tif', '.svg',
)
TEXT_EXTS = {'.txt', '.md', '.csv', '.tsv'}
PREPARE_EXTS = ('.md', '.txt', '.csv', '.json', '.yaml', '.yml', '.pdf', '.docx', '.pptx', '.xlsx')


def _run(argv):
    return subprocess.run(
        [sys.executable, *argv],
        cwd=REPO,
        capture_output=True,
        text=True,
    )


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _freeze_atime(path: Path):
    mtime_ns = path.stat().st_mtime_ns
    os.utime(path, ns=(ORIGINAL_ATIME_NS, mtime_ns))


def _forbid(test, needle: str, blob: str, what: str):
    if needle in blob:
        test.fail(f'{what} appeared in command output ({len(blob)} bytes)')


def _output_text(root: Path) -> str:
    if not root.exists():
        return ''
    parts = []
    for path in root.rglob('*'):
        if not path.is_file() or path.is_symlink():
            continue
        parts.append(path.read_text(encoding='utf-8', errors='replace'))
    return '\n'.join(parts)


def _matches(arg, link: Path) -> bool:
    if isinstance(arg, bytes):
        try:
            arg = os.fsdecode(arg)
        except ValueError:
            return False
    if not isinstance(arg, str):
        return False
    norm = os.path.normpath(arg)
    if norm == os.path.normpath(str(link)):
        return True
    return os.path.basename(norm) == link.name and os.path.dirname(norm) in ('', '.')


def _install_swap(link: Path, outside: Path):
    """On the next following open of `link`, point that directory entry outside.

    Opens that pass O_NOFOLLOW are left alone so a single open of the checked
    path still sees the original inode. A later open of the same path by name,
    without O_NOFOLLOW, observes the swapped link.
    """
    state = {'done': False}
    busy = {'v': False}

    def hook(event, args):
        if busy['v'] or state['done'] or event != 'open' or not args:
            return
        flags = args[2] if len(args) >= 3 and isinstance(args[2], int) else 0
        if flags & os.O_NOFOLLOW:
            return
        if not _matches(args[0], link):
            return
        busy['v'] = True
        try:
            state['done'] = True
            if not link.is_symlink():
                link.unlink()
                link.symlink_to(outside)
        finally:
            busy['v'] = False

    sys.addaudithook(hook)
    return state


def _worker():
    kind, link_s, outside_s, docs_s, extra_s = sys.argv[2:7]
    link = Path(link_s)
    outside = Path(outside_s)
    docs = Path(docs_s)
    _install_swap(link, outside)
    if kind == 'ingest':
        sys.argv = ['ingest_documents.py', '--docs', str(docs), '--output', extra_s]
        script = REPO / 'scripts' / 'ingest_documents.py'
    elif kind == 'prepare':
        sys.argv = [
            'prepare_evaluation.py', '--project', 'proj', '--docs', str(docs),
            '--output', extra_s,
        ]
        script = REPO / 'scripts' / 'prepare_evaluation.py'
    elif kind == 'gate':
        sys.argv = [
            'check_context_gate.py', '--project', 'proj', '--docs', str(docs),
            '--review', extra_s,
        ]
        script = REPO / 'scripts' / 'check_context_gate.py'
    else:
        raise SystemExit(f'unknown worker {kind}')
    runpy.run_path(str(script), run_name='__main__')


class SymlinkConfinementTests(unittest.TestCase):
    def setUp(self):
        if not hasattr(os, 'O_NOFOLLOW'):
            self.fail('os.O_NOFOLLOW is required to distinguish a following open')
        self.tmp = tempfile.TemporaryDirectory(prefix='symlink-confinement-')
        self.root = Path(self.tmp.name)
        self.outside_dir = self.root / 'outside'
        self.outside_dir.mkdir()
        self.outside = self.outside_dir / 'target.txt'
        self.payload = (MARKER + '\n').encode()
        self.outside.write_bytes(self.payload)
        self.outside_digest = _digest(self.payload)

    def tearDown(self):
        self.tmp.cleanup()

    def _assert_outside_untouched(self):
        self.assertEqual(self.outside.read_bytes(), self.payload)
        self.assertTrue(self.outside.is_file())

    def _ingest(self, docs: Path, output: Path):
        output.mkdir(parents=True, exist_ok=True)
        return _run([
            'scripts/ingest_documents.py', '--docs', str(docs), '--output', str(output),
        ])

    def _prepare(self, docs: Path, output: Path):
        return _run([
            'scripts/prepare_evaluation.py', '--project', 'proj',
            '--docs', str(docs), '--output', str(output),
        ])

    def _write_inside(self, docs: Path, name='ok.md'):
        docs.mkdir(parents=True, exist_ok=True)
        path = docs / name
        path.write_text(INSIDE + '\n', encoding='utf-8')
        return path

    def _assert_ingest_confined(self, proc, output: Path):
        blob = _output_text(output)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn(INSIDE, blob)
        _forbid(self, MARKER, blob, 'outside file text')
        _forbid(self, self.outside_digest, blob, 'sha256 of the outside file')
        self._assert_outside_untouched()

    def test_regular_file_is_ingested(self):
        docs = self.root / 'docs'
        self._write_inside(docs)
        output = self.root / 'out'
        proc = self._ingest(docs, output)
        blob = _output_text(output)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(INSIDE, blob)
        manifest = json.loads((output / 'multimodal_manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['sources'][0]['path'], 'ok.md')

    def test_ingest_relative_symlink_does_not_copy_sibling_file(self):
        # Layout used for project submissions: inputs/<team>/ next to inputs/<other>/.
        victim = self.root / 'inputs' / 'victim'
        victim.mkdir(parents=True)
        secret = victim / 'secret.md'
        secret.write_bytes(self.payload)
        docs = self.root / 'inputs' / 'attacker'
        self._write_inside(docs)
        link = docs / 'notes.md'
        link.symlink_to(os.path.relpath(secret, docs))
        self.outside = secret
        self.outside_digest = _digest(self.payload)
        output = self.root / 'out'
        proc = self._ingest(docs, output)
        self._assert_ingest_confined(proc, output)

    def test_ingest_absolute_and_nested_symlinks_do_not_copy_target(self):
        docs = self.root / 'docs'
        self._write_inside(docs)
        (docs / 'nested').mkdir()
        (docs / 'stolen.md').symlink_to(self.outside)
        (docs / 'nested' / 'stolen.txt').symlink_to(self.outside)
        (docs / 'NOTES.MD').symlink_to(self.outside)
        output = self.root / 'out'
        proc = self._ingest(docs, output)
        self._assert_ingest_confined(proc, output)

    def test_ingest_allowed_extensions_do_not_read_outside_target(self):
        docs = self.root / 'docs'
        self._write_inside(docs)
        for ext in INGEST_EXTS:
            (docs / f'link{ext}').symlink_to(self.outside)
        output = self.root / 'out'
        proc = self._ingest(docs, output)
        blob = _output_text(output)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn(INSIDE, blob)
        _forbid(self, self.outside_digest, blob, 'sha256 of the outside file')
        for ext in sorted(TEXT_EXTS):
            with self.subTest(ext=ext):
                _forbid(self, MARKER, blob, f'outside file text via {ext}')
        self._assert_outside_untouched()

    def test_ingest_long_target_prefix_is_not_stored(self):
        # The text extractor keeps up to one million characters. A confined
        # reader must not store the outside prefix at all.
        payload = (MARKER + '\n' + ('A' * 1_000_050)).encode()
        self.outside.write_bytes(payload)
        self.payload = payload
        self.outside_digest = _digest(payload)
        docs = self.root / 'docs'
        self._write_inside(docs)
        (docs / 'long.md').symlink_to(self.outside)
        output = self.root / 'out'
        proc = self._ingest(docs, output)
        self._assert_ingest_confined(proc, output)

    def test_ingest_does_not_walk_symlinked_directory(self):
        secret_dir = self.root / 'secret-dir'
        secret_dir.mkdir()
        (secret_dir / 'hidden.md').write_bytes(self.payload)
        docs = self.root / 'docs'
        self._write_inside(docs)
        (docs / 'alias').symlink_to(secret_dir, target_is_directory=True)
        output = self.root / 'out'
        proc = self._ingest(docs, output)
        self.outside = secret_dir / 'hidden.md'
        self.outside_digest = _digest(self.payload)
        self._assert_ingest_confined(proc, output)

    def test_ingest_after_git_checkout_does_not_copy_link_target(self):
        repo = self.root / 'repo'
        docs = repo / 'submission'
        docs.mkdir(parents=True)
        self._write_inside(docs)
        link = docs / 'notes.md'
        link.symlink_to(os.path.relpath(self.outside, docs))
        env = os.environ.copy()
        env.update({
            'GIT_AUTHOR_NAME': 'Test',
            'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test',
            'GIT_COMMITTER_EMAIL': 'test@example.com',
        })
        subprocess.run(['git', 'init', '-q'], cwd=repo, check=True, env=env)
        subprocess.run(['git', 'config', 'core.symlinks', 'true'], cwd=repo, check=True, env=env)
        subprocess.run(['git', 'add', 'submission'], cwd=repo, check=True, env=env)
        subprocess.run(['git', 'commit', '-q', '-m', 'submit'], cwd=repo, check=True, env=env)
        cloned = self.root / 'clone'
        subprocess.run(['git', 'clone', '-q', str(repo), str(cloned)], check=True, env=env)
        checked = cloned / 'submission' / 'notes.md'
        self.assertTrue(checked.is_symlink(), 'git checkout did not preserve the symlink')
        output = self.root / 'out'
        proc = self._ingest(cloned / 'submission', output)
        self._assert_ingest_confined(proc, output)

    def test_ingest_after_unzip_does_not_copy_link_target(self):
        pkg = self.root / 'pkg'
        pkg.mkdir()
        self._write_inside(pkg)
        (pkg / 'notes.md').symlink_to(os.path.relpath(self.outside, pkg))
        archive = self.root / 'submission.zip'
        subprocess.run(
            ['zip', '-qy', '-y', str(archive), 'notes.md', 'ok.md'],
            cwd=pkg, check=True,
        )
        unpacked = self.root / 'unpacked'
        unpacked.mkdir()
        subprocess.run(['unzip', '-q', str(archive), '-d', str(unpacked)], check=True)
        self.assertTrue((unpacked / 'notes.md').is_symlink(), 'unzip did not preserve the symlink')
        output = self.root / 'out'
        proc = self._ingest(unpacked, output)
        self._assert_ingest_confined(proc, output)

    def test_ingest_replace_between_lookup_and_read_does_not_copy(self):
        docs = self.root / 'docs'
        self._write_inside(docs)
        link = docs / 'race-link.md'
        link.write_text('RACE_FILE_ORIGINAL\n', encoding='utf-8')
        output = self.root / 'out'
        output.mkdir()
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), '--worker', 'ingest',
             str(link), str(self.outside), str(docs), str(output)],
            cwd=REPO, capture_output=True, text=True,
        )
        self._assert_ingest_confined(proc, output)
        self.assertTrue(
            link.is_symlink() or link.read_text(encoding='utf-8').startswith('RACE_FILE_ORIGINAL'),
            'race file was neither left in place nor swapped',
        )

    def test_prepare_symlink_extensions_are_not_hashed(self):
        docs = self.root / 'docs'
        self._write_inside(docs)
        for ext in PREPARE_EXTS:
            (docs / f'link{ext}').symlink_to(self.outside)
        output = self.root / 'out'
        proc = self._prepare(docs, output)
        blob = _output_text(output)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn('ok.md', blob)
        _forbid(self, MARKER, blob, 'outside file text')
        _forbid(self, self.outside_digest, blob, 'sha256 of the outside file')
        self._assert_outside_untouched()

    def test_prepare_replace_between_lookup_and_read_is_not_hashed(self):
        docs = self.root / 'docs'
        self._write_inside(docs)
        link = docs / 'race-link.md'
        link.write_text('RACE_FILE_ORIGINAL\n', encoding='utf-8')
        output = self.root / 'out'
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), '--worker', 'prepare',
             str(link), str(self.outside), str(docs), str(output)],
            cwd=REPO, capture_output=True, text=True,
        )
        blob = _output_text(output)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn('ok.md', blob)
        _forbid(self, self.outside_digest, blob, 'sha256 of the outside file')
        _forbid(self, MARKER, blob, 'outside file text')
        self._assert_outside_untouched()

    def _registry_local_path(self):
        registry = json.loads((REPO / 'context' / 'context_sources.json').read_text(encoding='utf-8'))
        for source in registry['required_sources']:
            if source.get('id') == 'CTX-001' and source.get('local_path'):
                return source['local_path']
        self.fail('CTX-001 local_path missing from context/context_sources.json')

    def _review(self, local_path: str) -> Path:
        review = self.root / 'context_review.json'
        review.write_text(json.dumps({
            'documents': [{
                'path': local_path,
                'sha256': '0' * 64,
                'read_complete': True,
                'summary': 'placeholder summary',
                'evidence_refs': ['placeholder'],
                'used_by_roles': ['CEO'],
            }],
        }), encoding='utf-8')
        return review

    def test_context_gate_symlink_is_not_read(self):
        local_path = self._registry_local_path()
        docs = self.root / 'docs'
        link = docs / local_path
        link.parent.mkdir(parents=True)
        link.symlink_to(self.outside)
        _freeze_atime(self.outside)
        review = self._review(local_path)
        proc = _run([
            'scripts/check_context_gate.py', '--project', 'proj',
            '--docs', str(docs), '--review', str(review),
        ])
        combined = proc.stdout + proc.stderr
        _forbid(self, MARKER, combined, 'outside file text')
        self.assertNotIn('PermissionError', proc.stderr)
        self.assertEqual(self.outside.stat().st_atime_ns, ORIGINAL_ATIME_NS)
        self._assert_outside_untouched()

    def test_context_gate_replace_between_lookup_and_read_is_not_read(self):
        local_path = self._registry_local_path()
        docs = self.root / 'docs'
        link = docs / local_path
        link.parent.mkdir(parents=True)
        link.write_text(INSIDE + '\n', encoding='utf-8')
        _freeze_atime(self.outside)
        review = self._review(local_path)
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), '--worker', 'gate',
             str(link), str(self.outside), str(docs), str(review)],
            cwd=REPO, capture_output=True, text=True,
        )
        combined = proc.stdout + proc.stderr
        _forbid(self, MARKER, combined, 'outside file text')
        self.assertNotIn('PermissionError', proc.stderr)
        self.assertEqual(
            self.outside.stat().st_atime_ns, ORIGINAL_ATIME_NS,
            'outside file was read after the path was checked\n' + proc.stderr,
        )
        self._assert_outside_untouched()


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--worker':
        _worker()
    else:
        unittest.main()
