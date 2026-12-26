import os
import threading

import pytest

from quota_burndown import util
from quota_burndown.util import atomic_write_text

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows refuses to replace a file another handle holds open")


@windows_only
def test_atomic_write_waits_out_a_reader_holding_the_file(tmp_path):
    """The restart flake: a reader polling capacity-service.json holds it open
    without delete sharing, so os.replace is refused until that handle closes.
    A replacement service crashed on the refusal instead of retrying."""
    path = tmp_path / "capacity-service.json"
    path.write_text("old", encoding="utf-8")
    reader = open(path, encoding="utf-8")  # Python never grants delete sharing
    threading.Timer(0.3, reader.close).start()
    atomic_write_text(path, "new")
    assert path.read_text(encoding="utf-8") == "new"
    assert [p.name for p in tmp_path.iterdir()] == ["capacity-service.json"], "no temp file left behind"


@windows_only
def test_atomic_write_gives_up_on_a_reader_that_never_closes(tmp_path, monkeypatch):
    monkeypatch.setattr(util, "REPLACE_RETRY_S", 0.2)
    path = tmp_path / "capacity-service.json"
    path.write_text("old", encoding="utf-8")
    with open(path, encoding="utf-8"):
        with pytest.raises(PermissionError):
            atomic_write_text(path, "new")
    assert path.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["capacity-service.json"], "no temp file left behind"


def test_atomic_write_fsyncs_before_replacing(tmp_path, monkeypatch):
    events = []
    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd):
        events.append("fsync")
        return real_fsync(fd)

    def spy_replace(src, dst):
        events.append("replace")
        return real_replace(src, dst)

    monkeypatch.setattr(util.os, "fsync", spy_fsync)
    monkeypatch.setattr(util.os, "replace", spy_replace)
    path = tmp_path / "credit-plans.json"
    atomic_write_text(path, '{"revision":0}')
    assert path.read_text(encoding="utf-8") == '{"revision":0}'
    assert "fsync" in events and "replace" in events
    assert events.index("fsync") < events.index("replace")


def test_atomic_write_cleans_up_temp_file_when_fsync_fails(tmp_path, monkeypatch):
    path = tmp_path / "credit-plans.json"
    path.write_text('{"revision":1}', encoding="utf-8")

    def failing_fsync(_fd):
        raise OSError("disk flush failed")

    monkeypatch.setattr(util.os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="disk flush failed"):
        atomic_write_text(path, '{"revision":2}')
    assert path.read_text(encoding="utf-8") == '{"revision":1}'
    assert [p.name for p in tmp_path.iterdir()] == ["credit-plans.json"], "no temp file left behind"
