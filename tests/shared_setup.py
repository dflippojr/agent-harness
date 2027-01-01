"""Issue #1238: four costs nearly every test paid again for the same result, paid once per process instead. Tests of a
Manager or an app each migrated an empty database through every step, parsed the same YAML, built the same request and
response validators, and ran the pinned gitleaks to read its version. Only immutable results are kept, and each test gets a
copy or a file of its own, so no test can see what another one left behind (tests/test_shared_setup.py). Installed by
conftest.py."""

from __future__ import annotations

import copy
import functools
import os
import tempfile
import threading
from pathlib import Path

import fastapi._compat.v2 as fastapi_fields
import yaml
from pydantic import TypeAdapter
from pydantic.fields import FieldInfo
from pydantic_core import PydanticUndefined

from harness import db, migrations, secret_scan

real_init = db.Database.__init__
real_safe_load = yaml.safe_load
real_type_adapter = TypeAdapter
real_problem = secret_scan.Scanner.problem

_template: bytes | None = None
_starting = threading.Lock()


# A new database ---------------------------------------------------------------------------------------------------------
def _what_migrates() -> tuple:
    """Everything that decides what a new database looks like, each migration step included. A test that patches any of
    it, or passes its own `migrations`, runs the real bootstrap and steps."""
    return (tuple(migrations.discover()), migrations.discover, migrations.apply_pending, migrations.validate,
            db.bootstrap, db.Database._ensure_search_index_columns, db.SCHEMA, db.APP_SETTINGS_SCHEMA, tuple(db.LEGACY_COLUMNS),
            db.BASELINE_VERSION, db.sqlite3.connect)


_unpatched = _what_migrates()


def template() -> bytes:
    """The file of a new database after every migration, made once per process by the real code. Bytes, not a file: no
    test can change it."""
    global _template
    if _template is None:
        with tempfile.TemporaryDirectory(prefix="harness-tests-db-") as folder:
            path = Path(folder) / "new.sqlite3"
            made = db.Database.__new__(db.Database)
            real_init(made, path)
            made.close()  # the last connection: SQLite moves the WAL into the file and removes it
            left = sorted(p.name for p in Path(folder).iterdir())
            assert left == [path.name], f"the template database is not one closed file: {left}"
            _template = path.read_bytes()
    return _template


def _start_from_template(path: Path) -> None:
    """Put a migrated, empty database at `path` if nothing is there yet."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _starting:  # a second thread that opens the same new path finds the whole file
        if not any(os.path.lexists(f"{path}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")):
            path.write_bytes(template())


@functools.wraps(real_init)
def _init(self, path, migrations=None, *, must_exist=False):
    if migrations is None and not must_exist and _what_migrates() == _unpatched:
        _start_from_template(path)
    real_init(self, path, migrations, must_exist=must_exist)


# YAML -------------------------------------------------------------------------------------------------------------------
@functools.lru_cache(maxsize=256)
def _parsed(text: str):
    return real_safe_load(text)


@functools.wraps(real_safe_load)
def _safe_load(stream):
    """The same text parses to the same value: each caller gets its own copy. An error is raised anew each time."""
    return copy.deepcopy(_parsed(stream)) if type(stream) is str else real_safe_load(stream)


# Request and response validators ----------------------------------------------------------------------------------------------------
_adapters: dict = {}
PLAIN = (type(None), type(PydanticUndefined), bool, int, float, str)


def _type_adapter(annotated, *, config=None):
    """FastAPI builds one TypeAdapter per parameter, body and response of every route, for every app. An adapter depends on
    the type and the field's settings alone and is never changed, so the apps of a process share it. Only a field without
    constraints whose settings are all plain values is shared; the rest are built anew."""
    key = _adapter_key(annotated) if config is None else None
    if key is None:
        return real_type_adapter(annotated, config=config)
    found = _adapters.get(key)
    if found is None:
        found = _adapters[key] = real_type_adapter(annotated, config=config)
    return found


def _adapter_key(annotated) -> tuple | None:
    """`repr` keeps types and values apart that compare equal, such as `int | str` and `str | int`, or 1 and True."""
    annotation, metadata = annotated.__origin__, annotated.__metadata__
    if len(metadata) != 1 or type(metadata[0]) is not FieldInfo or metadata[0].metadata:
        return None
    settings = metadata[0]._attributes_set
    if any(type(value) not in PLAIN for value in settings.values()):
        return None
    name = repr(annotation)
    # A class made anew for each app, by a function here or by FastAPI for a form: nothing would ever find it again.
    if "<locals>" in name or getattr(annotation, "__module__", "") == fastapi_fields.__name__:
        return None
    try:
        hash(annotation)
    except TypeError:
        return None
    return annotation, name, repr(sorted(settings.items()))


# The pinned gitleaks ----------------------------------------------------------------------------------------------------
_verified: dict[Path, tuple] = {}


def _problem_in(tools: Path):
    """A Scanner remembers the binary it verified by size and modification time, and every Manager makes a new Scanner.
    For the run's one shared binary in `tools`, the next Scanner starts from that memory, so it runs `gitleaks version`
    again only once the file has changed. A failed check and a binary anywhere else are never remembered."""
    @functools.wraps(real_problem)
    def problem(self) -> str:
        shared = self.dir.parent == tools
        if shared and self._checked is None:
            self._checked = _verified.get(self.binary)
        found = real_problem(self)
        if shared and not found and self._checked:
            _verified[self.binary] = self._checked
        return found
    return problem


def install(tools: Path) -> None:
    """`tools`: the folder of the run's pinned gitleaks."""
    db.Database.__init__ = _init
    yaml.safe_load = _safe_load
    fastapi_fields.TypeAdapter = _type_adapter
    secret_scan.Scanner.problem = _problem_in(Path(tools))
