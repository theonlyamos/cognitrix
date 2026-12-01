"""Choosing the folders people may add from (admins)."""
from pathlib import Path

import pytest

from cognitrix.common import folders


def test_check_allowed_says_what_is_wrong(tmp_path):
    good = tmp_path / 'work'
    good.mkdir()
    a_file = tmp_path / 'notes.txt'
    a_file.write_text('x')
    rows = folders.check_allowed([str(good), 'relative/path', str(tmp_path / 'missing'), str(a_file),
                                  str(Path.home() / '.ssh'), '  '])
    assert [r['ok'] for r in rows] == [True, False, False, False, False]
    assert rows[0]['path'] == str(good.resolve())
    assert 'full path' in rows[1]['problem']
    assert 'no folder' in rows[2]['problem']
    assert 'file' in rows[3]['problem']


def test_admin_browse_lists_folders_and_marks_protected_ones(tmp_path):
    (tmp_path / 'a').mkdir()
    (tmp_path / '.hidden').mkdir()
    (tmp_path / 'file.txt').write_text('x')
    listing = folders.admin_browse(str(tmp_path))
    assert [e['name'] for e in listing['entries']] == ['a']
    assert listing['parent'] == str(tmp_path.resolve().parent)
    assert [e['name'] for e in folders.admin_browse(str(tmp_path), hidden=True)['entries']] == ['.hidden', 'a']
    start = folders.admin_browse()
    assert start['path'] is None and start['entries']
    with pytest.raises(folders.FolderError):
        folders.admin_browse('/etc')
    with pytest.raises(folders.FolderError):
        folders.admin_browse(str(tmp_path / 'file.txt'))
