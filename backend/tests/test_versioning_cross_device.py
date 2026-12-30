"""版本归档的跨设备移动：Docker 下 /data 与 /data_versions 是不同卷。"""

import errno
from pathlib import Path

import pytest

from app.rag import versioning


class _Settings:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir


def test_archive_file_falls_back_on_exdev(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    src = data / "book.pdf"
    src.write_bytes(b"v1-bytes")
    settings = _Settings(data)

    real_replace = Path.replace

    def fake_replace(self, target):
        if self == src:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", fake_replace)
    target = versioning.archive_file(settings, "book.pdf", src, "v1")

    assert target == tmp_path / "data_versions" / "book.pdf" / "v1__book.pdf"
    assert target.read_bytes() == b"v1-bytes"
    assert not src.exists()


def test_move_file_reraises_other_oserror(tmp_path, monkeypatch):
    src = tmp_path / "a.pdf"
    dst = tmp_path / "b.pdf"
    src.write_bytes(b"x")

    def fake_replace(self, target):
        raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(Path, "replace", fake_replace)
    with pytest.raises(OSError) as excinfo:
        versioning._move_file(src, dst)

    assert excinfo.value.errno == errno.EACCES
    assert src.exists() and not dst.exists()
