"""Tests for "Continue on another machine" (git_handoff.py, handoff.py, and /devices handoff routes)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_device_sync import _pair, _until, pair, template, two  # noqa: F401 - fixtures

from cognitrix.devices import calls, git_handoff, handoff, turns
from cognitrix.devices import service as service_module

pytestmark = pytest.mark.sqlite_only


# ---------------------------------------------------------------------------
# Git test repository helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ['git', *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(path: Path, *, origin_url: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, 'init', '-b', 'main')
    _git(path, 'config', 'user.name', 'Test User')
    _git(path, 'config', 'user.email', 'test@example.com')
    _git(path, 'config', 'core.autocrlf', 'false')
    if origin_url:
        _git(path, 'remote', 'add', 'origin', origin_url)
    (path / '.gitignore').write_text('*.ignored\nbuild/\n', encoding='utf-8')
    (path / 'README.md').write_text('# Demo\nline1\n', encoding='utf-8')
    (path / 'app.py').write_text('def hello():\n    return "v1"\n', encoding='utf-8')
    (path / 'old.txt').write_text('to be deleted\n', encoding='utf-8')
    _git(path, 'add', '-A')
    _git(path, 'commit', '-m', 'Initial commit')
    return path


def _clone_pair(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a bare origin and two clean clones: sender and target."""
    origin = tmp_path / 'origin.git'
    subprocess.run(['git', 'init', '--bare', '-b', 'main', str(origin)], check=True, capture_output=True)
    seed = _init_repo(tmp_path / 'seed', origin_url=str(origin))
    _git(seed, 'push', '-u', 'origin', 'main')

    sender = tmp_path / 'sender_repo'
    target = tmp_path / 'target_repo'
    subprocess.run(['git', 'clone', str(origin), str(sender)], check=True, capture_output=True)
    subprocess.run(['git', 'clone', str(origin), str(target)], check=True, capture_output=True)
    for r in (sender, target):
        _git(r, 'config', 'user.name', 'Test User')
        _git(r, 'config', 'user.email', 'test@example.com')
        _git(r, 'config', 'core.autocrlf', 'false')
    return origin, sender, target


def _write_tar_from_entries(dest: Path, entries: list[tuple[tarfile.TarInfo, bytes | None]], mode: str = 'w') -> None:
    with tarfile.open(dest, mode) as tf:
        for info, data in entries:
            tf.addfile(info, io.BytesIO(data) if data is not None else None)


def _rewrite_outer_bundle(
    src_bundle: Path,
    dest_bundle: Path,
    *,
    mutate_files: dict[str, bytes] | None = None,
    mutate_manifest: dict | None = None,
    extra_members: list[tuple[tarfile.TarInfo, bytes | None]] | None = None,
) -> None:
    """Rebuild an outer handoff tar with controlled mutations for negative security/checksum tests."""
    contents: dict[str, bytes] = {}
    with tarfile.open(src_bundle, 'r:*') as tf:
        for member in tf.getmembers():
            stream = tf.extractfile(member)
            assert stream is not None
            contents[member.name] = stream.read()
    if mutate_files:
        contents.update(mutate_files)
    if mutate_manifest is not None:
        contents['manifest.json'] = json.dumps(mutate_manifest, sort_keys=True).encode('utf-8')
    entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
    for name, data in contents.items():
        info = tarfile.TarInfo(name=name)
        info.type = tarfile.REGTYPE
        info.size = len(data)
        info.mode = 0o644
        entries.append((info, data))
    if extra_members:
        entries.extend(extra_members)
    _write_tar_from_entries(dest_bundle, entries, mode='w')


# ---------------------------------------------------------------------------
# 1. Core bundle build / verify / apply round-trip
# ---------------------------------------------------------------------------


def test_full_roundtrip_commits_staged_unstaged_binary_untracked_and_gitignore(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    base_sha = _git(sender, 'rev-parse', 'HEAD')

    # Create feature branch with 2 commits not on origin/target
    _git(sender, 'checkout', '-b', 'feature/handoff')
    (sender / 'committed.txt').write_text('commit 1\n', encoding='utf-8')
    _git(sender, 'add', 'committed.txt')
    _git(sender, 'commit', '-m', 'Add committed.txt')
    (sender / 'committed.txt').write_text('commit 2\n', encoding='utf-8')
    _git(sender, 'add', 'committed.txt')
    _git(sender, 'commit', '-m', 'Update committed.txt')
    head_sha = _git(sender, 'rev-parse', 'HEAD')

    # Staged changes: modified file (which will ALSO get unstaged edits), new staged binary, deleted file, markdown --- / +++
    (sender / 'app.py').write_text('def hello():\n    return "staged"\n', encoding='utf-8')
    binary_staged = bytes(range(256)) + b'\x00\xff\xfeBIN'
    (sender / 'asset.bin').write_bytes(binary_staged)
    (sender / 'README.md').write_text('# Demo\n-- heading\n++ extra\n', encoding='utf-8')
    (sender / 'old.txt').unlink()
    _git(sender, 'add', 'app.py', 'asset.bin', 'README.md', 'old.txt')

    # Further unstaged edit on top of staged app.py + unstaged edit on committed.txt
    (sender / 'app.py').write_text('def hello():\n    return "unstaged_on_top"\n', encoding='utf-8')
    (sender / 'committed.txt').write_text('commit 2 + unstaged\n', encoding='utf-8')

    # Untracked files: text, nested binary, executable script, empty file, plus gitignored files
    (sender / 'notes.txt').write_text('hello untracked\n', encoding='utf-8')
    (sender / 'sub' / 'deep').mkdir(parents=True)
    untracked_bin = b'\x89PNG\r\n\x1a\n\x00\x01\x02'
    (sender / 'sub' / 'deep' / 'pic.bin').write_bytes(untracked_bin)
    script = sender / 'run.sh'
    script.write_text('#!/bin/sh\necho hi\n', encoding='utf-8')
    script.chmod(0o755)
    (sender / 'empty.txt').write_bytes(b'')
    # Gitignored files MUST NOT be included
    (sender / 'temp.ignored').write_text('ignore me\n', encoding='utf-8')
    (sender / 'build').mkdir()
    (sender / 'build' / 'out.o').write_bytes(b'obj')

    sender_status_before = _git(sender, 'status', '--porcelain=v1', '-uall')

    bundle_path = tmp_path / 'bundle.tar'
    built = git_handoff.build_bundle(sender, bundle_path)

    # Sender completely untouched by build
    assert _git(sender, 'status', '--porcelain=v1', '-uall') == sender_status_before
    assert built.manifest['format_version'] == 1
    assert built.manifest['git']['branch'] == 'feature/handoff'
    assert built.manifest['git']['head_sha'] == head_sha
    assert built.manifest['git']['base_head_sha'] == base_sha
    assert built.manifest['git']['commit_count'] == 2
    assert all(built.manifest['components'][k] is not None for k in (
        'commits_bundle', 'staged_patch', 'unstaged_patch', 'untracked_archive',
    ))
    untracked_names = {u['path'] for u in built.manifest['files']['untracked']}
    assert untracked_names == {'empty.txt', 'notes.txt', 'run.sh', 'sub/deep/pic.bin'}
    assert 'temp.ignored' not in untracked_names
    assert 'build/out.o' not in untracked_names

    # Apply to clean target
    applied = git_handoff.apply_bundle(bundle_path, target, expected_sha256=built.archive_sha256)
    assert applied['ok'] is True
    assert applied['branch'] == 'feature/handoff'
    assert applied['head_sha'] == head_sha
    assert applied['commit_count'] == 2
    assert applied['untracked_count'] == 4

    # Verify branch & commits
    assert _git(target, 'rev-parse', '--abbrev-ref', 'HEAD') == 'feature/handoff'
    assert _git(target, 'rev-parse', 'HEAD') == head_sha
    assert _git(target, 'log', '-1', '--format=%s') == 'Update committed.txt'

    # Verify staged vs unstaged distinction preserved bit-for-bit!
    assert _git(target, 'show', ':app.py') == 'def hello():\n    return "staged"'
    assert (target / 'app.py').read_text(encoding='utf-8') == 'def hello():\n    return "unstaged_on_top"\n'
    assert (target / 'asset.bin').read_bytes() == binary_staged
    assert not (target / 'old.txt').exists()
    assert 'D\told.txt' in _git(target, 'diff', '--cached', '--name-status')
    assert (target / 'committed.txt').read_text(encoding='utf-8') == 'commit 2 + unstaged\n'
    assert _git(target, 'show', ':committed.txt') == 'commit 2'

    # Verify untracked files + permissions + gitignore exclusion
    assert (target / 'notes.txt').read_text(encoding='utf-8') == 'hello untracked\n'
    assert (target / 'sub' / 'deep' / 'pic.bin').read_bytes() == untracked_bin
    assert (target / 'empty.txt').read_bytes() == b''
    assert (target / 'run.sh').stat().st_mode & 0o111
    assert not (target / 'temp.ignored').exists()
    assert not (target / 'build').exists()


def test_remote_url_credentials_are_stripped_from_manifest(tmp_path):
    repo = _init_repo(tmp_path / 'repo', origin_url='https://user:ghp_supersecret@github.com/Acme/App.git')
    built = git_handoff.build_bundle(repo, tmp_path / 'b.tar')
    assert 'ghp_supersecret' not in json.dumps(built.manifest)
    assert built.manifest['repo']['origin_url'] == 'https://github.com/Acme/App.git'
    assert built.manifest['repo']['origin_canonical'] == 'github.com/acme/app'


# ---------------------------------------------------------------------------
# 2. Dirty target, invalid repo state, diverged branch, repo mismatch refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('dirty_kind', ['unstaged', 'staged', 'untracked'])
def test_dirty_target_is_refused_without_modifying_user_work(tmp_path, dirty_kind):
    _, sender, target = _clone_pair(tmp_path)
    (sender / 'notes.txt').write_text('from sender\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'bundle.tar')

    if dirty_kind == 'unstaged':
        (target / 'app.py').write_text('precious local edit\n', encoding='utf-8')
    elif dirty_kind == 'staged':
        (target / 'app.py').write_text('precious staged edit\n', encoding='utf-8')
        _git(target, 'add', 'app.py')
    else:
        (target / 'local_wip.txt').write_text('precious untracked\n', encoding='utf-8')

    status_before = _git(target, 'status', '--porcelain=v1', '-uall')
    with pytest.raises(git_handoff.HandoffError) as exc:
        git_handoff.apply_bundle(built.path, target, expected_sha256=built.archive_sha256)
    assert exc.value.code == 'target_dirty'
    assert exc.value.status == 409
    assert _git(target, 'status', '--porcelain=v1', '-uall') == status_before
    assert not (target / 'notes.txt').exists()


def test_target_detached_head_mid_merge_mid_rebase_are_refused(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    (sender / 'new.txt').write_text('hi\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'bundle.tar')

    # Detached HEAD
    head = _git(target, 'rev-parse', 'HEAD')
    _git(target, 'checkout', '--detach', head)
    with pytest.raises(git_handoff.HandoffError) as detached:
        git_handoff.apply_bundle(built.path, target)
    assert detached.value.code == 'invalid_repo_state'
    assert 'detached' in detached.value.message.lower()
    _git(target, 'checkout', 'main')

    # Mid-merge
    (target / '.git' / 'MERGE_HEAD').write_text(f'{head}\n', encoding='utf-8')
    with pytest.raises(git_handoff.HandoffError) as merging:
        git_handoff.apply_bundle(built.path, target)
    assert merging.value.code == 'invalid_repo_state'
    assert 'merge' in merging.value.message.lower()
    (target / '.git' / 'MERGE_HEAD').unlink()

    # Mid-rebase
    (target / '.git' / 'rebase-merge').mkdir()
    with pytest.raises(git_handoff.HandoffError) as rebasing:
        git_handoff.apply_bundle(built.path, target)
    assert rebasing.value.code == 'invalid_repo_state'
    assert 'rebase' in rebasing.value.message.lower()


def test_diverged_and_ahead_target_branches_are_refused(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    # Sender commits on main
    (sender / 'sender_only.txt').write_text('s\n', encoding='utf-8')
    _git(sender, 'add', 'sender_only.txt')
    _git(sender, 'commit', '-m', 'Sender commit')
    built = git_handoff.build_bundle(sender, tmp_path / 'bundle.tar')

    # Target makes an independent commit on main -> diverged!
    (target / 'target_only.txt').write_text('t\n', encoding='utf-8')
    _git(target, 'add', 'target_only.txt')
    _git(target, 'commit', '-m', 'Target diverged commit')
    target_head = _git(target, 'rev-parse', 'HEAD')

    with pytest.raises(git_handoff.HandoffError) as exc:
        git_handoff.apply_bundle(built.path, target, expected_sha256=built.archive_sha256)
    assert exc.value.code == 'branch_diverged'
    assert exc.value.status == 409
    assert _git(target, 'rev-parse', 'HEAD') == target_head
    assert (target / 'target_only.txt').exists()
    assert not (target / 'sender_only.txt').exists()


def test_target_ahead_of_sender_is_refused(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    # Sender has only an untracked change on base commit
    (sender / 'u.txt').write_text('u\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'bundle.tar')

    # Target has moved ahead by 1 commit on main
    (target / 'ahead.txt').write_text('ahead\n', encoding='utf-8')
    _git(target, 'add', 'ahead.txt')
    _git(target, 'commit', '-m', 'Target ahead')
    ahead_sha = _git(target, 'rev-parse', 'HEAD')

    with pytest.raises(git_handoff.HandoffError) as exc:
        git_handoff.apply_bundle(built.path, target, expected_sha256=built.archive_sha256)
    assert exc.value.code == 'branch_diverged'
    assert _git(target, 'rev-parse', 'HEAD') == ahead_sha


def test_unrelated_repo_and_other_worktree_branch_are_refused(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    _git(sender, 'checkout', '-b', 'feat-wt')
    (sender / 'x.txt').write_text('x\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'bundle.tar')

    # Unrelated repo (distinct root commit content/history)
    unrelated = tmp_path / 'other_repo'
    unrelated.mkdir()
    _git(unrelated, 'init', '-b', 'main')
    _git(unrelated, 'config', 'user.name', 'Other User')
    _git(unrelated, 'config', 'user.email', 'other@example.com')
    (unrelated / 'different.txt').write_text('completely unrelated repo\n', encoding='utf-8')
    _git(unrelated, 'add', '-A')
    _git(unrelated, 'commit', '-m', 'Unrelated root')
    with pytest.raises(git_handoff.HandoffError) as mismatch:
        git_handoff.apply_bundle(built.path, unrelated)
    assert mismatch.value.code == 'repo_mismatch'

    # Branch checked out in another worktree of target
    wt_dir = tmp_path / 'target_wt'
    _git(target, 'worktree', 'add', '-b', 'feat-wt', str(wt_dir), 'main')
    with pytest.raises(git_handoff.HandoffError) as wt_err:
        git_handoff.apply_bundle(built.path, target)
    assert wt_err.value.code == 'branch_in_other_worktree'


# ---------------------------------------------------------------------------
# 3. Checksum mismatch rejection
# ---------------------------------------------------------------------------


def test_checksum_mismatch_rejects_outer_component_and_inner_file(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    (sender / 'app.py').write_text('modified\n', encoding='utf-8')
    (sender / 'extra.txt').write_text('untracked\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'bundle.tar')

    # 1. Wrong expected outer SHA-256
    with pytest.raises(git_handoff.HandoffError) as bad_outer:
        git_handoff.apply_bundle(built.path, target, expected_sha256='0' * 64)
    assert bad_outer.value.code == 'checksum_mismatch'

    # 2. Tampered unstaged.patch without updating manifest
    tampered_patch = tmp_path / 'tampered_patch.tar'
    _rewrite_outer_bundle(built.path, tampered_patch, mutate_files={'unstaged.patch': b'corrupted'})
    with pytest.raises(git_handoff.HandoffError) as bad_comp:
        git_handoff.apply_bundle(tampered_patch, target)
    assert bad_comp.value.code == 'checksum_mismatch'

    # 3. Tampered inner untracked file even if untracked.tar.gz outer SHA is updated
    bad_tar = tmp_path / 'bad_inner.tar.gz'
    info = tarfile.TarInfo(name='extra.txt')
    payload = b'TAMPERED!'
    info.size = len(payload)
    info.mode = 0o644
    _write_tar_from_entries(bad_tar, [(info, payload)], mode='w:gz')
    bad_tar_bytes = bad_tar.read_bytes()
    manifest = json.loads(json.dumps(built.manifest))
    manifest['components']['untracked_archive'] = {
        'filename': 'untracked.tar.gz',
        'size': len(bad_tar_bytes),
        'sha256': hashlib.sha256(bad_tar_bytes).hexdigest(),
    }
    tampered_inner = tmp_path / 'tampered_inner.tar'
    _rewrite_outer_bundle(built.path, tampered_inner, mutate_files={'untracked.tar.gz': bad_tar_bytes},
                          mutate_manifest=manifest)
    with pytest.raises(git_handoff.HandoffError) as bad_file:
        git_handoff.apply_bundle(tampered_inner, target)
    assert bad_file.value.code == 'checksum_mismatch'
    # Target never touched
    assert _git(target, 'status', '--porcelain=v1', '-uall') == ''


# ---------------------------------------------------------------------------
# 4. Path traversal, symlink, hardlink, and device-node rejection
# ---------------------------------------------------------------------------


def test_build_rejects_symlinks_hardlinks_and_fifos(tmp_path):
    _, sender, _ = _clone_pair(tmp_path)

    # Symlink file
    sym = sender / 'link.txt'
    sym.symlink_to('/etc/hostname')
    with pytest.raises(git_handoff.HandoffError) as err_sym:
        git_handoff.build_bundle(sender, tmp_path / 'b1.tar')
    assert err_sym.value.code == 'unsafe_path'
    sym.unlink()

    # Symlink directory escape
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.txt').write_text('nope\n', encoding='utf-8')
    symdir = sender / 'escape_dir'
    symdir.symlink_to(outside)
    with pytest.raises(git_handoff.HandoffError) as err_symdir:
        git_handoff.build_bundle(sender, tmp_path / 'b2.tar')
    assert err_symdir.value.code == 'unsafe_path'
    symdir.unlink()

    # Hardlinked untracked file
    target_hl = tmp_path / 'outside_hardlink.txt'
    target_hl.write_text('hl\n', encoding='utf-8')
    hl = sender / 'hard.txt'
    os.link(target_hl, hl)
    with pytest.raises(git_handoff.HandoffError) as err_hl:
        git_handoff.build_bundle(sender, tmp_path / 'b3.tar')
    assert err_hl.value.code == 'unsafe_path'
    hl.unlink()

    # FIFO special node
    fifo = sender / 'pipe.fifo'
    os.mkfifo(fifo)
    with pytest.raises(git_handoff.HandoffError) as err_fifo:
        git_handoff.build_bundle(sender, tmp_path / 'b4.tar')
    assert err_fifo.value.code == 'unsafe_path'
    fifo.unlink()


@pytest.mark.parametrize('kind', ['traversal', 'absolute', 'dotgit', 'symlink', 'hardlink', 'fifo', 'chardev'])
def test_verify_rejects_malicious_untracked_tar_members(tmp_path, kind):
    _, sender, target = _clone_pair(tmp_path)
    (sender / 'good.txt').write_text('ok\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'base.tar')

    bad_inner = tmp_path / f'bad_{kind}.tar.gz'
    if kind == 'traversal':
        info = tarfile.TarInfo(name='../escaped.txt')
        data = b'pwn'
        info.size = len(data)
        entries = [(info, data)]
    elif kind == 'absolute':
        info = tarfile.TarInfo(name='/tmp/evil.txt')
        data = b'pwn'
        info.size = len(data)
        entries = [(info, data)]
    elif kind == 'dotgit':
        info = tarfile.TarInfo(name='.git/hooks/post-checkout')
        data = b'#!/bin/sh\necho pwn\n'
        info.size = len(data)
        entries = [(info, data)]
    elif kind == 'symlink':
        info = tarfile.TarInfo(name='sym')
        info.type = tarfile.SYMTYPE
        info.linkname = '/etc/passwd'
        entries = [(info, None)]
    elif kind == 'hardlink':
        info = tarfile.TarInfo(name='hl')
        info.type = tarfile.LNKTYPE
        info.linkname = 'README.md'
        entries = [(info, None)]
    elif kind == 'fifo':
        info = tarfile.TarInfo(name='pipe')
        info.type = tarfile.FIFOTYPE
        entries = [(info, None)]
    else:
        info = tarfile.TarInfo(name='devnull')
        info.type = tarfile.CHRTYPE
        info.devmajor = 1
        info.devminor = 3
        entries = [(info, None)]

    _write_tar_from_entries(bad_inner, entries, mode='w:gz')
    raw = bad_inner.read_bytes()
    manifest = json.loads(json.dumps(built.manifest))
    manifest['components']['untracked_archive'] = {
        'filename': 'untracked.tar.gz',
        'size': len(raw),
        'sha256': hashlib.sha256(raw).hexdigest(),
    }
    crafted = tmp_path / f'crafted_{kind}.tar'
    _rewrite_outer_bundle(built.path, crafted, mutate_files={'untracked.tar.gz': raw}, mutate_manifest=manifest)

    with pytest.raises(git_handoff.HandoffError) as exc:
        git_handoff.apply_bundle(crafted, target)
    assert exc.value.code == 'unsafe_path'
    assert not (tmp_path / 'escaped.txt').exists()
    assert _git(target, 'status', '--porcelain=v1', '-uall') == ''


def test_verify_rejects_outer_traversal_and_malicious_patch_paths(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    (sender / 'app.py').write_text('changed\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'base.tar')

    # Malicious outer member
    evil_info = tarfile.TarInfo(name='../outer_escape.txt')
    evil_info.size = 3
    crafted_outer = tmp_path / 'outer_evil.tar'
    _rewrite_outer_bundle(built.path, crafted_outer, extra_members=[(evil_info, b'pwn')])
    with pytest.raises(git_handoff.HandoffError) as exc:
        git_handoff.verify_bundle(crafted_outer, tmp_path / 'out1')
    assert exc.value.code == 'unsafe_path'

    # Malicious patch targeting .. (both with ---/+++ and empty-file diff --git only)
    evil_patch = b'diff --git a/../pwn.txt b/../pwn.txt\nnew file mode 100644\nindex 0000000..e69de29\n'
    manifest = json.loads(json.dumps(built.manifest))
    manifest['components']['unstaged_patch'] = {
        'filename': 'unstaged.patch',
        'size': len(evil_patch),
        'sha256': hashlib.sha256(evil_patch).hexdigest(),
    }
    crafted_patch = tmp_path / 'patch_evil.tar'
    _rewrite_outer_bundle(built.path, crafted_patch, mutate_files={'unstaged.patch': evil_patch},
                          mutate_manifest=manifest)
    with pytest.raises(git_handoff.HandoffError) as exc2:
        git_handoff.verify_bundle(crafted_patch, tmp_path / 'out2')
    assert exc2.value.code == 'unsafe_path'

    # Tampered patch sneaking .env while manifest says include_secrets=False
    secret_patch = b'diff --git a/.env b/.env\nnew file mode 100644\n--- /dev/null\n+++ b/.env\n@@ -0,0 +1 @@\n+K=V\n'
    manifest['components']['unstaged_patch'] = {
        'filename': 'unstaged.patch',
        'size': len(secret_patch),
        'sha256': hashlib.sha256(secret_patch).hexdigest(),
    }
    crafted_secret_patch = tmp_path / 'patch_secret.tar'
    _rewrite_outer_bundle(built.path, crafted_secret_patch, mutate_files={'unstaged.patch': secret_patch},
                          mutate_manifest=manifest)
    with pytest.raises(git_handoff.HandoffError) as exc3:
        git_handoff.verify_bundle(crafted_secret_patch, tmp_path / 'out3')
    assert exc3.value.code == 'unsafe_path'


def test_concurrent_apply_on_same_target_is_rejected_with_repo_busy(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    (sender / 'wip.txt').write_text('hello\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'concurrent.tar')

    with git_handoff._repo_write_lock(target):  # noqa: SLF001
        with pytest.raises(git_handoff.HandoffError) as busy:
            git_handoff.apply_bundle(built.path, target, expected_sha256=built.archive_sha256)
        assert busy.value.code == 'repo_busy'
        assert busy.value.status == 409


# ---------------------------------------------------------------------------
# 5. Secret exclusion by default & opt-in include_secrets
# ---------------------------------------------------------------------------


def test_default_secret_exclusion_and_explicit_opt_in(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    # Create sensitive untracked files + a normal Python file with "secret" in its name
    (sender / '.env').write_text('API_KEY=123\n', encoding='utf-8')
    (sender / '.env.production').write_text('PROD=456\n', encoding='utf-8')
    (sender / 'tls.key').write_text('PRIVATE KEY\n', encoding='utf-8')
    (sender / 'cert.pem').write_text('CERT\n', encoding='utf-8')
    (sender / 'credentials.json').write_text('{"token":"x"}\n', encoding='utf-8')
    (sender / 'secrets.yaml').write_text('pw: 123\n', encoding='utf-8')
    (sender / 'src').mkdir()
    (sender / 'src' / 'secret_helper.py').write_text('def mask(v): return "***"\n', encoding='utf-8')

    # Default: secrets excluded and surfaced in manifest
    default_bundle = tmp_path / 'default.tar'
    built = git_handoff.build_bundle(sender, default_bundle)
    excluded_paths = {e['path'] for e in built.manifest['excluded_secrets']}
    assert excluded_paths == {'.env', '.env.production', 'tls.key', 'cert.pem', 'credentials.json', 'secrets.yaml'}
    included_paths = {u['path'] for u in built.manifest['files']['untracked']}
    assert included_paths == {'src/secret_helper.py'}

    applied = git_handoff.apply_bundle(default_bundle, target, expected_sha256=built.archive_sha256)
    assert (target / 'src' / 'secret_helper.py').exists()
    for p in excluded_paths:
        assert not (target / p).exists()
    assert {e['path'] for e in applied['excluded_secrets']} == excluded_paths

    # Clean target and retry with include_secrets=True
    (target / 'src' / 'secret_helper.py').unlink()
    (target / 'src').rmdir()
    opt_in_bundle = tmp_path / 'opt_in.tar'
    built_opt = git_handoff.build_bundle(sender, opt_in_bundle, include_secrets=True)
    assert built_opt.manifest['include_secrets'] is True
    assert built_opt.manifest['excluded_secrets'] == []
    git_handoff.apply_bundle(opt_in_bundle, target, expected_sha256=built_opt.archive_sha256, allow_secrets=True)
    assert (target / '.env').read_text(encoding='utf-8') == 'API_KEY=123\n'
    assert (target / 'tls.key').exists()
    assert (target / 'credentials.json').exists()


def test_receiver_rejects_secret_file_when_allow_secrets_is_false(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    (sender / '.env').write_text('SECRET=1\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'with_sec.tar', include_secrets=True)
    with pytest.raises(git_handoff.HandoffError) as exc:
        git_handoff.apply_bundle(built.path, target, expected_sha256=built.archive_sha256, allow_secrets=False)
    assert exc.value.code == 'unsafe_path'
    assert not (target / '.env').exists()


def test_tracked_secret_modifications_excluded_by_default_and_gitignored_collision_refused(tmp_path):
    origin, sender, target = _clone_pair(tmp_path)
    # Track a .env file in origin so both clones have it
    (sender / '.env').write_text('PUBLIC_PLACEHOLDER=1\n', encoding='utf-8')
    _git(sender, 'add', '.env')
    _git(sender, 'commit', '-m', 'Track env template')
    _git(sender, 'push', 'origin', 'main')
    _git(target, 'pull', '--ff-only')

    # Modify tracked .env + normal file on sender
    (sender / '.env').write_text('REAL_SECRET=do_not_leak\n', encoding='utf-8')
    _git(sender, 'add', '.env')
    (sender / 'app.py').write_text('def hello():\n    return "ok"\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'tracked_sec.tar')
    assert any(e['path'] == '.env' and e['scope'] == 'staged' for e in built.manifest['excluded_secrets'])

    git_handoff.apply_bundle(built.path, target, expected_sha256=built.archive_sha256)
    assert (target / '.env').read_text(encoding='utf-8') == 'PUBLIC_PLACEHOLDER=1\n'
    assert (target / 'app.py').read_text(encoding='utf-8') == 'def hello():\n    return "ok"\n'

    # Clean target and verify gitignored collision is refused rather than overwritten
    _git(target, 'checkout', '--', 'app.py')
    (target / '.git' / 'info' / 'exclude').write_text('local_keep.txt\n', encoding='utf-8')
    (target / 'local_keep.txt').write_text('keep me on target\n', encoding='utf-8')
    (sender / 'local_keep.txt').write_text('incoming from sender\n', encoding='utf-8')
    built2 = git_handoff.build_bundle(sender, tmp_path / 'collide.tar')
    with pytest.raises(git_handoff.HandoffError) as collide:
        git_handoff.apply_bundle(built2.path, target, expected_sha256=built2.archive_sha256)
    assert collide.value.code == 'untracked_conflict'
    assert (target / 'local_keep.txt').read_text(encoding='utf-8') == 'keep me on target\n'


# ---------------------------------------------------------------------------
# 6. Size-cap enforcement (build & verify)
# ---------------------------------------------------------------------------


def test_size_caps_enforced_on_build_and_verify(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    (sender / 'big.bin').write_bytes(b'A' * 2048)

    with pytest.raises(git_handoff.HandoffError) as per_file:
        git_handoff.build_bundle(sender, tmp_path / 'b1.tar', max_file_bytes=1024, max_bundle_bytes=10_000)
    assert per_file.value.code == 'file_too_large'
    assert per_file.value.status == 413

    (sender / 'big.bin').write_bytes(b'A' * 800)
    (sender / 'big2.bin').write_bytes(b'B' * 800)
    with pytest.raises(git_handoff.HandoffError) as total_cap:
        git_handoff.build_bundle(sender, tmp_path / 'b2.tar', max_file_bytes=1024, max_bundle_bytes=1200)
    assert total_cap.value.code == 'bundle_too_large'
    assert total_cap.value.status == 413

    # Build with higher limit, verify/apply with smaller limit (guards against tar-bombs too!)
    built = git_handoff.build_bundle(sender, tmp_path / 'ok.tar', max_file_bytes=4096, max_bundle_bytes=65_536)
    with pytest.raises(git_handoff.HandoffError) as recv_file_cap:
        git_handoff.verify_bundle(built.path, tmp_path / 'v1', max_file_bytes=500, max_bundle_bytes=65_536)
    assert recv_file_cap.value.code == 'file_too_large'

    with pytest.raises(git_handoff.HandoffError) as recv_total_cap:
        git_handoff.verify_bundle(built.path, tmp_path / 'v2', max_file_bytes=4096, max_bundle_bytes=1000)
    assert recv_total_cap.value.code == 'bundle_too_large'


# ---------------------------------------------------------------------------
# 7. Atomic rollback on mid-apply failure
# ---------------------------------------------------------------------------


def test_rollback_on_mid_apply_failure_new_branch_and_existing_branch(tmp_path):
    _, sender, target = _clone_pair(tmp_path)
    orig_target_head = _git(target, 'rev-parse', 'HEAD')

    # Case A: New feature branch + commits + staged new file + unstaged edit + untracked file
    _git(sender, 'checkout', '-b', 'feature/fail-rollback')
    (sender / 'c1.txt').write_text('commit\n', encoding='utf-8')
    _git(sender, 'add', 'c1.txt')
    _git(sender, 'commit', '-m', 'Feature commit')
    (sender / 'staged_new.txt').write_text('staged\n', encoding='utf-8')
    _git(sender, 'add', 'staged_new.txt')
    (sender / 'app.py').write_text('unstaged edit\n', encoding='utf-8')
    (sender / 'untracked.txt').write_text('untracked\n', encoding='utf-8')
    built = git_handoff.build_bundle(sender, tmp_path / 'rb_new.tar')

    def fail_on_untracked(step: str) -> None:
        if step == 'untracked':
            raise RuntimeError('simulated disk full mid-apply')

    with pytest.raises(git_handoff.HandoffError) as exc:
        git_handoff.apply_bundle(built.path, target, expected_sha256=built.archive_sha256,
                                 _on_apply_step=fail_on_untracked)
    assert exc.value.code == 'apply_failed'
    assert exc.value.details.get('rolled_back') is True
    # Target is 100% restored to original branch, commit, and clean tree!
    assert _git(target, 'rev-parse', '--abbrev-ref', 'HEAD') == 'main'
    assert _git(target, 'rev-parse', 'HEAD') == orig_target_head
    assert _git(target, 'status', '--porcelain=v1', '-uall') == ''
    assert _git(target, 'branch', '--list', 'feature/fail-rollback') == ''
    assert not (target / 'staged_new.txt').exists()
    assert not (target / 'untracked.txt').exists()

    # Case B: Fast-forwarding existing branch (main) fails mid-apply -> main ref rolled back!
    _git(sender, 'checkout', 'main')
    (sender / 'm1.txt').write_text('main commit\n', encoding='utf-8')
    _git(sender, 'add', 'm1.txt')
    _git(sender, 'commit', '-m', 'Main commit')
    (sender / 'm_untracked.txt').write_text('u\n', encoding='utf-8')
    built_main = git_handoff.build_bundle(sender, tmp_path / 'rb_main.tar')

    with pytest.raises(git_handoff.HandoffError) as exc2:
        git_handoff.apply_bundle(built_main.path, target, expected_sha256=built_main.archive_sha256,
                                 _on_apply_step=fail_on_untracked)
    assert exc2.value.details.get('rolled_back') is True
    assert _git(target, 'rev-parse', '--abbrev-ref', 'HEAD') == 'main'
    assert _git(target, 'rev-parse', 'HEAD') == orig_target_head
    assert _git(target, 'status', '--porcelain=v1', '-uall') == ''
    assert not (target / 'm1.txt').exists()


# ---------------------------------------------------------------------------
# 8. End-to-end P2P transfer over DeviceSync + sender safety + stash_on_sender
# ---------------------------------------------------------------------------


@pytest.fixture
async def paired(two):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    return sa, sb


def _mock_session(owner: str, folders: list[dict] | None = None, **extra):
    fields = {
        'id': 'chat-handoff-1',
        'user_id': owner,
        'agent_id': 'agent-1',
        'incognito': False,
        'public_link_id': None,
        'visitor_key': None,
        'runs_on': None,
        'turn_on': None,
        'turn_at': None,
        'run_id': None,
        'project_id': None,
        'computer': None,
        'folders': folders,
        'granted_access': None,
    }
    chat = SimpleNamespace(**{**fields, **extra})
    chat.scratch_path = lambda: '/nowhere/scratch'
    chat.saved_folders = []
    chat.saved_runs_on = []

    async def set_folders(new_folders):
        chat.saved_folders.append(new_folders)
        chat.folders = new_folders

    async def set_runs_on(dev):
        chat.saved_runs_on.append(dev)
        chat.runs_on = dev

    chat.set_folders = set_folders
    chat.set_runs_on = set_runs_on
    return chat


async def test_p2p_handoff_end_to_end_sender_safety_and_stash(paired, tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.sessions.base import Session

    sa, sb = paired
    _, sender_repo, target_repo = _clone_pair(tmp_path)
    monkeypatch.setattr(settings, 'tools_root', tmp_path.resolve())
    monkeypatch.setattr(settings, 'workdir', (tmp_path / 'data').resolve())
    monkeypatch.setenv('COGNITRIX_ALLOWED_FOLDERS', str(tmp_path.resolve()))
    monkeypatch.setattr(service_module, '_service', sa)

    # Prepare sender state: branch commit + staged + unstaged + untracked + excluded .env
    _git(sender_repo, 'checkout', '-b', 'feature/p2p')
    (sender_repo / 'p2p.py').write_text('x = 1\n', encoding='utf-8')
    _git(sender_repo, 'add', 'p2p.py')
    _git(sender_repo, 'commit', '-m', 'P2P commit')
    (sender_repo / 'app.py').write_text('def hello():\n    return "p2p-staged"\n', encoding='utf-8')
    _git(sender_repo, 'add', 'app.py')
    (sender_repo / 'p2p.py').write_text('x = 2\n', encoding='utf-8')
    (sender_repo / 'draft.txt').write_text('untracked p2p\n', encoding='utf-8')
    (sender_repo / '.env').write_text('TOKEN=keep_local\n', encoding='utf-8')

    sender_chat = _mock_session(sa.engine.owner, folders=[{'path': str(sender_repo), 'access': 'write', 'primary': True}])
    receiver_chat = _mock_session(sb.engine.owner, folders=[{'path': str(target_repo), 'access': 'write', 'primary': True}])

    async def fake_session_get(sid):
        # DeviceSync._serve binds serving_device to sb on receiver calls
        cur = calls.serving_device.get()
        if cur is sb:
            return receiver_chat if sid == receiver_chat.id else None
        return sender_chat if sid == sender_chat.id else None

    monkeypatch.setattr(Session, 'get', staticmethod(fake_session_get))

    target_id = sb.home.identity().id

    # 1. Inspect over P2P
    preview = await handoff.inspect_handoff(sa.engine.owner, sender_chat, target_device=target_id)
    assert preview['source']['branch'] == 'feature/p2p'
    assert preview['source']['commit_count'] == 1
    assert {e['path'] for e in preview['source']['excluded_secrets']} == {'.env'}
    assert preview['target']['target']['path'] == str(target_repo.resolve())
    assert preview['target']['target']['ready'] is True

    # 2. Failed transfer (target dirty) MUST leave sender completely untouched even with stash_on_sender=True!
    (target_repo / 'dirty.txt').write_text('wip\n', encoding='utf-8')
    sender_status_before = _git(sender_repo, 'status', '--porcelain=v1', '-uall')
    with pytest.raises(git_handoff.HandoffError) as dirty_err:
        await handoff.execute_handoff(
            sa.engine.owner,
            sender_chat,
            target_device=target_id,
            target_path=str(target_repo),
            stash_on_sender=True,
        )
    assert dirty_err.value.code == 'target_dirty'
    assert _git(sender_repo, 'status', '--porcelain=v1', '-uall') == sender_status_before
    assert _git(sender_repo, 'stash', 'list') == ''
    assert sender_chat.runs_on is None
    (target_repo / 'dirty.txt').unlink()

    # 3. Confirmed transfer with stash_on_sender=True & switch_thread=True
    result = await handoff.execute_handoff(
        sa.engine.owner,
        sender_chat,
        target_device=target_id,
        target_path=str(target_repo),
        stash_on_sender=True,
        switch_thread=True,
    )
    assert result['status'] == 'completed'
    assert result['stashed'] is True
    assert result['thread_switched'] is True
    assert sender_chat.runs_on == target_id
    assert {e['path'] for e in result['excluded_secrets']} == {'.env'}

    # Receiver got exact branch, commits, staged, unstaged, untracked — and NO .env!
    assert _git(target_repo, 'rev-parse', '--abbrev-ref', 'HEAD') == 'feature/p2p'
    assert _git(target_repo, 'show', ':app.py') == 'def hello():\n    return "p2p-staged"'
    assert (target_repo / 'p2p.py').read_text(encoding='utf-8') == 'x = 2\n'
    assert (target_repo / 'draft.txt').read_text(encoding='utf-8') == 'untracked p2p\n'
    assert not (target_repo / '.env').exists()

    # Sender stashed transferred files, while excluded .env remained safely intact on sender!
    assert 'cognitrix-handoff' in _git(sender_repo, 'stash', 'list')
    assert (sender_repo / '.env').read_text(encoding='utf-8') == 'TOKEN=keep_local\n'
    assert not (sender_repo / 'draft.txt').exists()

    # Status lookup is owner-scoped
    fetched = handoff.get_transfer(result['id'], sa.engine.owner)
    assert fetched is not None and fetched['status'] == 'completed'
    assert handoff.get_transfer(result['id'], 'someone-else') is None


async def test_bundle_offer_rejects_unauthorized_peer(paired, tmp_path, monkeypatch):
    sa, sb = paired
    monkeypatch.setattr(service_module, '_service', sa)
    bundle = tmp_path / 'secret.tar'
    bundle.write_bytes(b'data')
    with handoff.offer_bundle('some-other-device', bundle, 1024) as token:
        with pytest.raises(calls.CallError) as exc:
            await calls.OPS['git_handoff_bundle'](sb.home.identity().id, {'token': token}, AsyncMock())
        assert exc.value.code == 'missing'


# ---------------------------------------------------------------------------
# 9. API Route Auth & Authorization Tests
# ---------------------------------------------------------------------------


async def test_handoff_api_routes_enforce_auth_and_group_authorization(paired, tmp_path, monkeypatch):
    from fastapi import HTTPException

    from cognitrix.api.routes import devices, sessions
    from cognitrix.config import settings

    sa, sb = paired
    _, sender_repo, target_repo = _clone_pair(tmp_path)
    monkeypatch.setattr(settings, 'tools_root', tmp_path.resolve())
    monkeypatch.setattr(settings, 'workdir', (tmp_path / 'data').resolve())
    monkeypatch.setenv('COGNITRIX_ALLOWED_FOLDERS', str(tmp_path.resolve()))
    monkeypatch.setattr(service_module, '_service', sa)

    owner = sa.engine.owner
    owner_ctx = SimpleNamespace(user=SimpleNamespace(id=owner, email='owner@example.com'))
    other_ctx = SimpleNamespace(user=SimpleNamespace(id='other-user', email='other@example.com'))
    anon_ctx = SimpleNamespace(user=None)
    target_id = sb.home.identity().id
    chat = _mock_session(owner, folders=[{'path': str(sender_repo), 'access': 'write', 'primary': True}])

    monkeypatch.setattr(sessions, '_load_authorized_session', AsyncMock(return_value=(None, chat)))

    # 1. Unauthenticated -> 401
    with pytest.raises(HTTPException) as unauth:
        await devices.inspect_chat_handoff(chat.id, ctx=anon_ctx)
    assert unauth.value.status_code == 401

    # 2. Different user than chat owner -> 403
    with pytest.raises(HTTPException) as not_owner:
        await devices.inspect_chat_handoff(chat.id, ctx=other_ctx)
    assert not_owner.value.status_code == 403

    # 3. Incognito chat -> 403
    chat.incognito = True
    with pytest.raises(HTTPException) as incog:
        await devices.inspect_chat_handoff(chat.id, ctx=owner_ctx)
    assert incog.value.status_code == 403
    chat.incognito = False

    # 4. Unknown or self target device -> 404
    for bad_dev in ('unknown-device', turns.this_device()):
        with pytest.raises(HTTPException) as bad:
            await devices.start_chat_handoff(
                chat.id,
                devices.HandoffCreateBody(target_device=bad_dev),
                ctx=owner_ctx,
            )
        assert bad.value.status_code == 404

    # 5. Disallowed folder outside allowed_roots -> 400
    with pytest.raises(HTTPException) as disallowed:
        await devices.inspect_chat_handoff(chat.id, source_path='/etc', ctx=owner_ctx)
    assert disallowed.value.status_code == 400

    # 6. Older peer without git_handoff_inspect op -> 409 needs update
    saved_op = calls.OPS.pop('git_handoff_inspect')
    try:
        with pytest.raises(HTTPException) as old_peer:
            await devices.inspect_chat_handoff(chat.id, target_device=target_id, ctx=owner_ctx)
        assert old_peer.value.status_code == 409
        assert 'needs an update' in old_peer.value.detail
    finally:
        calls.OPS['git_handoff_inspect'] = saved_op

    # 7. Authorized inspect + start + status lookup (and 404 for another user)
    (sender_repo / 'route_file.txt').write_text('from route\n', encoding='utf-8')
    from cognitrix.sessions.base import Session

    monkeypatch.setattr(Session, 'get', AsyncMock(return_value=None))
    preview = await devices.inspect_chat_handoff(
        chat.id, target_device=target_id, target_path=str(target_repo), ctx=owner_ctx,
    )
    assert preview['source']['path'] == str(sender_repo.resolve())
    assert preview['target']['target']['ready'] is True

    res = await devices.start_chat_handoff(
        chat.id,
        devices.HandoffCreateBody(
            target_device=target_id,
            target_path=str(target_repo),
            stash_on_sender=False,
            switch_thread=False,
        ),
        ctx=owner_ctx,
    )
    assert res['status'] == 'completed'
    assert (target_repo / 'route_file.txt').read_text(encoding='utf-8') == 'from route\n'
    # Sender untouched when stash_on_sender=False
    assert (sender_repo / 'route_file.txt').read_text(encoding='utf-8') == 'from route\n'

    # Status route: owner can see it, other user gets 404
    status = await devices.get_handoff_status(res['id'], ctx=owner_ctx)
    assert status['id'] == res['id'] and status['status'] == 'completed'
    with pytest.raises(HTTPException) as hidden:
        await devices.get_handoff_status(res['id'], ctx=other_ctx)
    assert hidden.value.status_code == 404

    # 8. Active turn on chat -> 409 busy
    sa.local_turns.add(chat.id)
    try:
        with pytest.raises(HTTPException) as busy_err:
            await devices.start_chat_handoff(
                chat.id,
                devices.HandoffCreateBody(target_device=target_id, target_path=str(target_repo)),
                ctx=owner_ctx,
            )
        assert busy_err.value.status_code == 409
    finally:
        sa.local_turns.discard(chat.id)

    # 9. Non-group-owner user on a shared install -> 403
    other_chat = _mock_session('other-user', folders=[{'path': str(sender_repo), 'access': 'write', 'primary': True}])
    monkeypatch.setattr(sessions, '_load_authorized_session', AsyncMock(return_value=(None, other_chat)))
    monkeypatch.setattr(
        type(sa),
        '_check_owner',
        lambda self, uid: (_ for _ in ()).throw(
            service_module.DeviceError("This device's group belongs to another person on it.", 403),
        ),
    )
    with pytest.raises(HTTPException) as non_group_owner:
        await devices.inspect_chat_handoff(other_chat.id, ctx=other_ctx)
    assert non_group_owner.value.status_code == 403
