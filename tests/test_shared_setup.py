"""The setup work the suite does once per process (tests/shared_setup.py, #1238) gives each test what the real code would,
and nothing another test left behind."""

import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace
from typing import Annotated, Literal

import pytest
import yaml
from pydantic import Field

import shared_setup
from harness import api, db, migrations, secret_scan
from test_module_runners import runner_manager


def _content(path) -> dict:
    """The whole database: its schema, version and journal mode, and every row of every table."""
    with closing(sqlite3.connect(path)) as conn:
        schema = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()
        tables = [name for kind, name, _, _ in schema if kind == "table"]
        return {"schema": schema, "version": conn.execute("PRAGMA user_version").fetchone(),
                "journal": conn.execute("PRAGMA journal_mode").fetchone(),
                "rows": {name: conn.execute(f'SELECT * FROM "{name}"').fetchall() for name in tables}}


def _migrated_for_real(path):
    made = db.Database.__new__(db.Database)
    shared_setup.real_init(made, path)
    made.close()
    return path


def test_a_new_database_is_the_one_the_real_migrations_make(tmp_path):
    real = _content(_migrated_for_real(tmp_path / "real.sqlite3"))
    db.Database(tmp_path / "copied.sqlite3").close()
    assert _content(tmp_path / "copied.sqlite3") == real
    assert real["version"] == (migrations.latest_version(migrations.discover()),)


def test_a_write_to_one_new_database_reaches_no_other(tmp_path):
    before = shared_setup.template()
    with closing(db.Database(tmp_path / "one.sqlite3")) as one:
        one.set_meta("left-behind", "yes")
        with closing(db.Database(tmp_path / "two.sqlite3")) as two:
            assert one.get_meta("left-behind") == "yes" and two.get_meta("left-behind") == ""
    assert shared_setup.template() == before
    with closing(db.Database(tmp_path / "three.sqlite3")) as three:
        assert three.get_meta("left-behind") == ""


def test_an_existing_database_is_opened_not_replaced(tmp_path):
    path = tmp_path / "kept.sqlite3"
    with closing(db.Database(path)) as first:
        first.set_meta("mine", "1")
    with closing(db.Database(path)) as again:
        assert again.get_meta("mine") == "1"


@pytest.mark.parametrize("suffix", ["", "-wal", "-journal"])
def test_no_template_is_written_beside_a_file_the_database_left(tmp_path, suffix):
    left = tmp_path / f"new.sqlite3{suffix}"
    left.write_bytes(b"")
    shared_setup._start_from_template(tmp_path / "new.sqlite3")
    assert [p.name for p in tmp_path.iterdir()] == [left.name] and left.read_bytes() == b""


def test_a_test_that_changes_the_migrations_runs_them_for_real(tmp_path, monkeypatch):
    def add_table(conn):
        conn.execute("CREATE TABLE added_by_this_test (id TEXT)")
    steps = [*migrations.discover()]
    steps.append((steps[-1][0] + 1, add_table))
    given = tmp_path / "given.sqlite3"
    db.Database(given, migrations=steps).close()
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "discover", lambda: steps)
        db.Database(tmp_path / "patched.sqlite3").close()
    # One step replaced inside its own module, as `discover` finds it.
    number, last = migrations.discover()[-1]
    module = next(m for name, m in sys.modules.items() if name.startswith(f"harness.migrations.{number:04d}_"))

    def last_and_a_table(conn):
        last(conn)
        add_table(conn)
    monkeypatch.setattr(module, "up", last_and_a_table)
    db.Database(tmp_path / "step.sqlite3").close()
    for path in (given, tmp_path / "patched.sqlite3", tmp_path / "step.sqlite3"):
        assert "added_by_this_test" in _content(path)["rows"]


def test_parsed_yaml_is_the_callers_own():
    text = "a: &x [1, {b: 2}]\nc: *x\n"
    first = yaml.safe_load(text)
    assert first == shared_setup.real_safe_load(text)
    first["a"][1]["b"] = "changed"
    assert yaml.safe_load(text) == {"a": [1, {"b": 2}], "c": [1, {"b": 2}]}
    for _ in range(2):
        with pytest.raises(yaml.YAMLError):
            yaml.safe_load("a: [")


def _key(annotation, **settings):
    return shared_setup._adapter_key(Annotated[annotation, Field(**settings)])


def test_validators_are_shared_only_between_equal_fields():
    assert _key(list[int], title="t") == _key(list[int], title="t") is not None
    assert _key(int | str) != _key(str | int)
    assert _key(int, default=1) != _key(int, default=True)
    assert _key(Literal[1]) != _key(Literal[True])
    assert _key(int, ge=1) is None and _key(list, default=[]) is None  # a constraint; a value a test could change

    class MadeHere:
        pass
    assert _key(MadeHere) is None  # an app that defines its own model would only fill the memory


def test_an_app_with_shared_validators_has_the_same_document(tmp_path, monkeypatch):
    real_type_adapter = shared_setup.real_type_adapter
    built = []

    def build(annotated, *, config=None):
        built.append(annotated)
        return real_type_adapter(annotated, config=config)

    def app(name):
        """An app, and how many validators were built for it."""
        folder = tmp_path / name
        folder.mkdir()
        manager = runner_manager(folder)
        try:
            built.clear()
            return api.create_app(manager), len(built)
        finally:
            manager.db.close()
    monkeypatch.setattr(shared_setup, "real_type_adapter", build)
    first, _ = app("one")
    kept = dict(shared_setup._adapters)
    second, built_again = app("two")
    monkeypatch.setattr(shared_setup.fastapi_fields, "TypeAdapter", build)
    real, all_of_them = app("real")
    # A FastAPI or pydantic change that ends the sharing, or keeps something new for every app, shows here.
    assert built_again < all_of_them / 4 and shared_setup._adapters == kept
    assert first.openapi() == real.openapi() == second.openapi()


def _stand_in_binary_runs(tools, monkeypatch, versions):
    """Puts a stand-in binary in `tools` that reports each of `versions` in turn; returns the list of its runs."""
    runs = []

    def run(*args, **kwargs):
        runs.append(args)
        return SimpleNamespace(stdout=versions[min(len(runs), len(versions)) - 1])
    monkeypatch.setattr(secret_scan.subprocess, "run", run)
    scanner = secret_scan.Scanner(tools)
    scanner.dir.mkdir(parents=True)
    scanner.binary.write_bytes(b"one")
    return runs


def test_the_pinned_binary_is_run_again_only_once_it_changed(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_scan.Scanner, "problem", shared_setup._problem_in(tmp_path))
    runs = _stand_in_binary_runs(tmp_path, monkeypatch, [secret_scan.VERSION, "0.0.1"])
    assert [secret_scan.Scanner(tmp_path).problem() for _ in range(3)] == ["", "", ""] and len(runs) == 1
    secret_scan.Scanner(tmp_path).binary.write_bytes(b"another build")
    for count in (2, 3):  # a failed check is made again
        assert "is version 0.0.1" in secret_scan.Scanner(tmp_path).problem() and len(runs) == count


def test_a_binary_outside_the_shared_tools_is_checked_by_every_scanner(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_scan.Scanner, "problem", shared_setup._problem_in(tmp_path / "shared"))
    runs = _stand_in_binary_runs(tmp_path / "own", monkeypatch, [secret_scan.VERSION])
    assert [secret_scan.Scanner(tmp_path / "own").problem() for _ in range(2)] == ["", ""] and len(runs) == 2
