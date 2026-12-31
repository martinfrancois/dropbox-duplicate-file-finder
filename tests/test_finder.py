import csv
import importlib.util
import time
import traceback
from pathlib import Path

import dropbox
import pytest

import checkpoints

ROOT = Path(__file__).resolve().parent.parent

HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64


def file_entry(path, content_hash, size):
    return dropbox.files.FileMetadata(
        name=path.rsplit("/", 1)[-1],
        id="id:" + path.strip("/").replace("/", "-"),
        path_lower=path,
        content_hash=content_hash,
        size=size,
    )


PAGE_ONE = [
    dropbox.files.FolderMetadata(name="photos", id="id:photos", path_lower="/photos"),
    file_entry("/photos/img_0001.jpg", HASH_A, 2048),
    file_entry("/photos/2024/img_0001.jpg", HASH_A, 2048),
    file_entry("/notes.txt", HASH_B, 12),
]

PAGE_TWO = [
    file_entry("/backup/img_0001.jpg", HASH_A, 2048),
    file_entry("/documents/report.pdf", HASH_C, 512),
    file_entry("/archive/report.pdf", HASH_C, 512),
]


class FakeDropbox:
    """Answers the two listing calls the script makes and nothing else."""

    def __init__(self, **kwargs):
        self.calls = []

    def files_list_folder(self, path, recursive=False):
        self.calls.append(("files_list_folder", path, recursive))
        return dropbox.files.ListFolderResult(entries=PAGE_ONE, cursor="cursor-1", has_more=True)

    def files_list_folder_continue(self, cursor):
        self.calls.append(("files_list_folder_continue", cursor))
        return dropbox.files.ListFolderResult(entries=PAGE_TWO, cursor="cursor-2", has_more=False)


@pytest.fixture
def finder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setenv("DROPBOX_OAUTH2_ACCESS_TOKEN", "unused")
    monkeypatch.setenv("DROPBOX_OAUTH2_ACCESS_TOKEN_EXPIRATION", "2030-01-01T00:00:00")
    monkeypatch.setenv("DROPBOX_OAUTH2_REFRESH_TOKEN", "unused")
    monkeypatch.setenv("DROPBOX_APP_KEY", "unused")
    monkeypatch.setenv("DROPBOX_APP_SECRET", "unused")
    monkeypatch.setattr(dropbox, "Dropbox", FakeDropbox)

    spec = importlib.util.spec_from_file_location("finder", ROOT / "find_duplicates.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "load_dotenv", lambda: False)
    module.main([])
    return module


def test_groups_files_by_content_hash_and_keeps_only_duplicates(finder):
    assert finder.duplicate_files == {
        HASH_A: ["/photos/img_0001.jpg", "/photos/2024/img_0001.jpg", "/backup/img_0001.jpg"],
        HASH_C: ["/documents/report.pdf", "/archive/report.pdf"],
    }
    assert finder.hash_to_size_dict[HASH_A] == 2048
    assert finder.count["file"] == 6


def test_writes_one_tsv_row_per_duplicate_group(finder, tmp_path):
    with (tmp_path / "duplicate_files.tsv").open(newline="") as handle:
        rows = list(csv.reader(handle, delimiter="\t"))

    assert rows == [
        ["Hash", "Size", "Paths"],
        [HASH_A, "2048", "/photos/img_0001.jpg", "/photos/2024/img_0001.jpg", "/backup/img_0001.jpg"],
        [HASH_C, "512", "/documents/report.pdf", "/archive/report.pdf"],
    ]


def test_only_lists_and_never_deletes(finder):
    assert finder.dbx.calls == [
        ("files_list_folder", "", True),
        ("files_list_folder_continue", "cursor-1"),
    ]


@pytest.mark.parametrize("retries", [1, 3])
def test_retry_waits_only_between_attempts(finder, monkeypatch, capsys, retries):
    sleeps = []
    monkeypatch.setattr(finder.time, "sleep", sleeps.append)
    calls = 0

    def fail():
        nonlocal calls
        calls += 1
        raise OSError("boom")

    with pytest.raises(RuntimeError, match=f"exhausted {retries} attempts") as error:
        finder.retry_with_backoff(fail, retries=retries)

    assert calls == retries
    assert isinstance(error.value.__cause__, OSError)
    assert len(sleeps) == retries - 1
    notices = [line for line in capsys.readouterr().out.splitlines() if "retrying" in line]
    assert len(notices) == retries - 1
    for attempt, notice in enumerate(notices, start=1):
        assert f"attempt {attempt}/{retries}" in notice
        assert "OSError: boom" in notice


@pytest.mark.parametrize("message", [
    "Invalid return character(s) in header value: 'Bearer invented\r\nsecret'",
    'Invalid value in HTTP header "Authorization": "Bearer invented-secret"',
])
def test_an_error_that_quotes_the_token_is_reported_without_it(finder, capsys, message):
    def fail():
        raise ValueError(message)

    with pytest.raises(RuntimeError) as error:
        finder.retry_with_backoff(fail, retries=2)

    shown = capsys.readouterr().out + "".join(traceback.format_exception(error.value))
    assert "ValueError: Invalid" in shown
    assert "Bearer [hidden]" in shown
    assert "invented" not in shown and "secret" not in shown


def test_interrupting_the_wait_does_not_show_the_token(finder, monkeypatch):
    def fail():
        raise ValueError("Invalid header value: 'Bearer invented'")

    def interrupt(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(finder.time, "sleep", interrupt)
    with pytest.raises(KeyboardInterrupt) as error:
        finder.retry_with_backoff(fail, retries=2)

    assert error.value.__context__ is None


@pytest.mark.parametrize("api_error", [False, True])
def test_retry_does_not_duplicate_files(finder, monkeypatch, api_error):
    class InterruptedDropbox(FakeDropbox):
        def __init__(self):
            super().__init__()
            self.interrupted = False

        def files_list_folder_continue(self, cursor):
            if not self.interrupted:
                self.interrupted = True
                if api_error:
                    raise dropbox.exceptions.ApiError("test-request", dropbox.files.ListFolderError.path(
                        dropbox.files.LookupError.not_found), None, None)
                raise OSError("temporary connection failure")
            return super().files_list_folder_continue(cursor)

    (Path("backup") / "checkpoint.json").unlink()
    finder.dbx = InterruptedDropbox()
    monkeypatch.setattr(finder.time, "sleep", lambda _seconds: None)
    finder.retry_with_backoff(lambda: finder.get_all_files(""))
    assert finder.hash_to_path_dict[HASH_A] == [
        "/photos/img_0001.jpg", "/photos/2024/img_0001.jpg", "/backup/img_0001.jpg",
    ]
    assert finder.count["file"] == 6


def test_missing_backup_directory_is_created(finder, tmp_path):
    assert (tmp_path / "backup" / "checkpoint.json").is_file()
    assert finder.count["file"] == 6


def load_finder(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setenv("DROPBOX_OAUTH2_ACCESS_TOKEN", "unused")
    monkeypatch.setenv("DROPBOX_OAUTH2_ACCESS_TOKEN_EXPIRATION", "2030-01-01T00:00:00")
    monkeypatch.setenv("DROPBOX_OAUTH2_REFRESH_TOKEN", "unused")
    monkeypatch.setenv("DROPBOX_APP_KEY", "unused")
    monkeypatch.setenv("DROPBOX_APP_SECRET", "unused")
    spec = importlib.util.spec_from_file_location("finder", ROOT / "find_duplicates.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "load_dotenv", lambda: False)
    return module


def assert_header_only_tsv(path):
    with path.open(newline="") as handle:
        assert list(csv.reader(handle, delimiter="\t")) == [["Hash", "Size", "Paths"]]


def test_empty_account_writes_a_completed_checkpoint_and_header_only_tsv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class EmptyDropbox(FakeDropbox):
        def files_list_folder(self, path, recursive=False):
            self.calls.append(("files_list_folder", path, recursive))
            return dropbox.files.ListFolderResult(entries=[], cursor="empty", has_more=False)

    client = EmptyDropbox()
    monkeypatch.setattr(dropbox, "Dropbox", lambda **kwargs: client)
    finder = load_finder(monkeypatch)
    finder.main([])

    state = checkpoints.load_checkpoint()
    checkpoints.validate(state)
    assert state["complete"] is True
    assert state["cursor"] is None
    assert state["count"] == 0
    assert state["paths"] == {}
    assert state["sizes"] == {}
    assert_header_only_tsv(tmp_path / "duplicate_files.tsv")
    assert client.calls == [("files_list_folder", "", True)]


def test_unique_files_write_a_completed_checkpoint_and_header_only_tsv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class UniqueDropbox(FakeDropbox):
        def files_list_folder(self, path, recursive=False):
            self.calls.append(("files_list_folder", path, recursive))
            return dropbox.files.ListFolderResult(
                entries=[file_entry("/one.txt", HASH_A, 12), file_entry("/two.txt", HASH_B, 24)],
                cursor="unique",
                has_more=False,
            )

    client = UniqueDropbox()
    monkeypatch.setattr(dropbox, "Dropbox", lambda **kwargs: client)
    finder = load_finder(monkeypatch)
    finder.main([])

    state = checkpoints.load_checkpoint()
    checkpoints.validate(state)
    assert state["complete"] is True
    assert state["cursor"] is None
    assert state["count"] == 2
    assert state["paths"] == {HASH_A: ["/one.txt"], HASH_B: ["/two.txt"]}
    assert state["sizes"] == {HASH_A: 12, HASH_B: 24}
    assert_header_only_tsv(tmp_path / "duplicate_files.tsv")


def test_token_with_inner_line_break_is_not_printed(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    finder = load_finder(monkeypatch)
    monkeypatch.setenv("DROPBOX_OAUTH2_ACCESS_TOKEN", "invented-token\nsecond-part")

    with pytest.raises(SystemExit) as exit_info:
        finder.main([])

    captured = capsys.readouterr()
    assert exit_info.value.code == 2
    assert "DROPBOX_OAUTH2_ACCESS_TOKEN" in captured.err
    assert "invented-token" not in captured.out + captured.err
    assert "second-part" not in captured.out + captured.err


def test_whitespace_around_credentials_is_stripped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seen = {}

    class CapturingDropbox(FakeDropbox):
        def files_list_folder(self, path, recursive=False):
            self.calls.append(("files_list_folder", path, recursive))
            return dropbox.files.ListFolderResult(entries=[], cursor="empty", has_more=False)

    def make_client(**kwargs):
        seen.update(kwargs)
        return CapturingDropbox()

    monkeypatch.setattr(dropbox, "Dropbox", make_client)
    finder = load_finder(monkeypatch)
    monkeypatch.setenv("DROPBOX_OAUTH2_ACCESS_TOKEN", "  invented-token\r\n")
    monkeypatch.setenv("DROPBOX_APP_KEY", "\t invented-key ")
    finder.main([])

    assert seen["oauth2_access_token"] == "invented-token"
    assert seen["app_key"] == "invented-key"


def test_completes_when_no_time_elapses(finder, monkeypatch, capsys):
    monkeypatch.setattr(finder.time, "monotonic", lambda: 100.0)
    capsys.readouterr()

    finder.main(["--restart"])

    assert "Files processed per second on average: 0\n" in capsys.readouterr().out


def test_rate_after_resume_leaves_out_files_from_the_earlier_run(finder, monkeypatch, capsys):
    monkeypatch.setattr(finder, "BACKUP_EVERY_X_FETCHES", 1)

    class Interrupted(FakeDropbox):
        def files_list_folder_continue(self, cursor):
            raise KeyboardInterrupt

    monkeypatch.setattr(dropbox, "Dropbox", Interrupted)
    with pytest.raises(KeyboardInterrupt):
        finder.main(["--restart"])
    monkeypatch.setattr(dropbox, "Dropbox", FakeDropbox)
    clock = iter([100.0, 102.0])
    monkeypatch.setattr(finder.time, "monotonic", lambda: next(clock))
    capsys.readouterr()

    finder.main(["--resume"])

    # Three files from this run in two seconds, not all six.
    assert "Files processed per second on average: 1.5\n" in capsys.readouterr().out
