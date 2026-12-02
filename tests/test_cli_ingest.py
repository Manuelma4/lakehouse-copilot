import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from arena_copilot import cli
from arena_copilot.snapshot import SnapshotError, default_fixture, validate_snapshot


def test_simultaneous_imports_publish_only_validated_copies(tmp_path, monkeypatch):
    state = tmp_path / "state"
    active = state / "ACTIVE"
    waiting = Barrier(2, timeout=10)
    replace = Path.replace

    def wait_at_publication(path, target):
        if target == active:
            waiting.wait()
        return replace(path, target)

    monkeypatch.setenv("ARENA_STATE", str(state))
    monkeypatch.setattr(Path, "replace", wait_at_publication)
    args = ["--state", str(state), "ingest", str(default_fixture())]
    with ThreadPoolExecutor(max_workers=2) as pool:
        imports = [pool.submit(cli.main, args) for _ in range(2)]
        for request in imports:
            request.result(timeout=15)

    copies = set((state / "snapshots").iterdir())
    assert len(copies) == 2
    assert Path(active.read_text(encoding="utf-8")) in copies
    assert set(state.iterdir()) == {active, state / "snapshots"}
    for copy in copies:
        validate_snapshot(copy)


def test_failed_copy_validation_preserves_the_previous_import(tmp_path, monkeypatch):
    state = tmp_path / "state"
    source = default_fixture()
    args = ["--state", str(state), "ingest", str(source)]
    cli.main(args)
    active = state / "ACTIVE"
    previous = active.read_bytes()
    valid_copy = Path(previous.decode("utf-8"))
    before = validate_snapshot(valid_copy)

    def corrupt_incoming_copy(path):
        if path != source:
            payload = path / "bronze" / "events.jsonl"
            payload.write_bytes(payload.read_bytes() + b"\n")
        return validate_snapshot(path)

    monkeypatch.setattr(cli, "validate_snapshot", corrupt_incoming_copy)
    with pytest.raises(SnapshotError, match="Checksum mismatch"):
        cli.main(args)

    assert active.read_bytes() == previous
    assert validate_snapshot(valid_copy) == before
    assert set((state / "snapshots").iterdir()) == {valid_copy}


@pytest.mark.parametrize("layout", ["same", "nested", "state_alias", "snapshots_alias", "case_alias", "case_nested"])
def test_rejects_state_paths_that_write_inside_the_source(tmp_path, monkeypatch, capsys, layout):
    source = tmp_path / "source"
    shutil.copytree(default_fixture(), source)
    state = tmp_path / "state"
    if layout == "same":
        state = source
    elif layout == "nested":
        state = source / "state"
    elif layout == "state_alias":
        state.symlink_to(source, target_is_directory=True)
    elif layout == "snapshots_alias":
        state.mkdir()
        (state / "snapshots").symlink_to(source, target_is_directory=True)
    else:
        alias = source.with_name("SOURCE")
        if not alias.exists() or not alias.samefile(source):
            pytest.skip("requires a case-insensitive test filesystem")
        state = alias if layout == "case_alias" else alias / "new-state"

    def unexpected_copy(*args):
        pytest.fail("Ingest attempted to copy the source into itself")

    before = sorted(source.rglob("*"))
    monkeypatch.setattr(cli.shutil, "copytree", unexpected_copy)
    with pytest.raises(SystemExit) as error:
        cli.main(["--state", str(state), "ingest", str(source)])

    assert error.value.code == 2
    assert "outside the source snapshot" in capsys.readouterr().err
    assert sorted(source.rglob("*")) == before


@pytest.mark.parametrize("stage", ["write", "replace"])
def test_activation_failure_keeps_the_previous_import_and_removes_the_new_copy(tmp_path, monkeypatch, stage):
    state = tmp_path / "state"
    args = ["--state", str(state), "ingest", str(default_fixture())]
    cli.main(args)
    active = state / "ACTIVE"
    previous = active.read_bytes()
    valid_copy = Path(previous.decode("utf-8"))
    replace = Path.replace

    def fail_activation(path, target):
        if target == active:
            raise OSError("activation failed")
        return replace(path, target)

    write = Path.write_text

    def fail_pointer_write(path, *args, **kwargs):
        if path.name == "pointer":
            raise OSError("activation failed")
        return write(path, *args, **kwargs)

    if stage == "write":
        monkeypatch.setattr(Path, "write_text", fail_pointer_write)
    else:
        monkeypatch.setattr(Path, "replace", fail_activation)
    with pytest.raises(OSError, match="activation failed"):
        cli.main(args)

    assert active.read_bytes() == previous
    validate_snapshot(valid_copy)
    assert set((state / "snapshots").iterdir()) == {valid_copy}
    assert set(state.iterdir()) == {active, state / "snapshots"}
