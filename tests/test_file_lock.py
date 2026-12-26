import os

import pytest

from backend.file_lock import file_lock


def test_file_lock_creates_parent_directories_and_allows_reuse(tmp_path):
    path = tmp_path / "nested" / "metadata" / "index.lock"
    with file_lock(path):
        assert path.is_file()
    with file_lock(path):
        assert path.is_file()


@pytest.mark.skipif(os.name == "nt", reason="flock is POSIX-only")
def test_file_lock_excludes_another_open_handle_until_exit(tmp_path):
    import fcntl

    path = tmp_path / "index.lock"
    with path.open("a+b") as contender:
        with file_lock(path):
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_file_lock_releases_after_body_raises(tmp_path):
    path = tmp_path / "index.lock"

    def fail_write():
        raise RuntimeError("write failed")

    with pytest.raises(RuntimeError, match="write failed"):
        with file_lock(path):
            fail_write()
    if os.name != "nt":
        import fcntl

        with path.open("a+b") as contender:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(contender, fcntl.LOCK_UN)
    with file_lock(path):
        assert path.is_file()
