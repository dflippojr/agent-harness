"""Issue #1058: the OpenAPI tools under tools/openapi run in-process here, so coverage and Sonar measure them.

tools/openapi/export_schema.py writes and checks the committed OpenAPI document (the CI `openapi` job runs its
`--check` against the real file; these tests point it at scratch files). tools/openapi/record_event_samples.py turns
recorded SSE events into tests/fixtures/sse_event_samples.json (#1014); these tests point it at a scratch file.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / "openapi" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


export_schema = _load("export_schema")
record = _load("record_event_samples")


# export_schema ---------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def document() -> str:
    # Building the app is the slow part; every case below compares against this one document.
    return export_schema.document()


def test_document_is_the_full_openapi_contract_in_javascript_number_form(document):
    parsed = json.loads(document)
    assert parsed["openapi"].startswith("3.")
    assert parsed["paths"], "no routes in the exported document"
    assert document.endswith("}\n")
    assert document == json.dumps(parsed, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def test_whole_floats_become_integers_the_way_json_stringify_writes_them():
    value = {"a": 1.0, "b": [2.0, 2.5, {"c": 3.0}], "d": "4.0", "e": True, "f": None}
    assert export_schema._as_javascript(value) == {"a": 1, "b": [2, 2.5, {"c": 3}], "d": "4.0", "e": True, "f": None}
    assert type(export_schema._as_javascript(1.0)) is int
    assert type(export_schema._as_javascript(1.5)) is float


@pytest.fixture
def committed(tmp_path, monkeypatch, document):
    path = tmp_path / "openapi.json"
    monkeypatch.setattr(export_schema, "COMMITTED", path)
    monkeypatch.setattr(export_schema, "ROOT", tmp_path)
    monkeypatch.setattr(export_schema, "document", lambda: document)
    return path


def test_write_then_check_passes(committed, document, capsys):
    assert export_schema.main(["--write"]) == 0
    assert committed.read_bytes() == document.encode("utf-8")  # LF line ends on every platform
    assert export_schema.main(["--check"]) == 0
    assert capsys.readouterr().err == ""


def test_check_fails_on_a_stale_document_and_names_the_fix(committed, capsys):
    committed.write_text("{}\n", encoding="utf-8")
    assert export_schema.main(["--check"]) == 1
    err = capsys.readouterr().err
    assert "openapi.json is stale" in err and "export_schema.py --write" in err
    assert committed.read_text(encoding="utf-8") == "{}\n", "--check must not rewrite the document"


def test_no_flag_prints_the_document_as_utf8(committed, document, capsysbinary):
    assert export_schema.main([]) == 0
    assert capsysbinary.readouterr().out == document.encode("utf-8")
    assert not committed.exists()


# record_event_samples --------------------------------------------------------------------------------------------


def _event(type_: str, **data) -> dict:
    return {"type": type_, "data": data}


def _write_events(folder: Path, *batches: list[dict]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for index, batch in enumerate(batches):
        lines = [json.dumps(event) for event in batch]
        (folder / f"events-{index}.jsonl").write_text("\n".join(lines) + "\n\n", encoding="utf-8")
    (folder / "other.jsonl").write_text("not json\n", encoding="utf-8")  # not an events-*.jsonl file: ignored


def test_load_reads_every_event_file_and_scrubs_machine_paths(tmp_path):
    checkout_file = str(record.ROOT / "harness" / "api.py")
    home_file = str(Path.home() / "projects" / "x")
    _write_events(tmp_path, [_event("a", path=checkout_file)], [_event("b", path=home_file, n=1)])
    events = record.load(tmp_path)
    assert [event["type"] for event in events] == ["a", "b"]
    # json.dumps spells Windows separators as escaped backslashes; the placeholder replaces that spelling.
    assert events[0]["data"]["path"].startswith("/checkout") and str(record.ROOT) not in events[0]["data"]["path"]
    assert events[1]["data"]["path"].startswith("/home/user") and events[1]["data"]["n"] == 1


def test_scrub_leaves_root_paths_alone(monkeypatch):
    monkeypatch.setattr(record, "ROOT", Path("/"))
    assert record._scrub('{"p": "/etc/x"}') == '{"p": "/etc/x"}'


def test_fields_go_one_level_into_nested_objects():
    event = {"type": "t", "data": {"a": 1, "b": {"c": {"d": 1}}}}
    assert record._fields(event) == {"type", "data", "data.a", "data.b"}
    assert record._fields([1, 2]) == set()


def test_samples_keep_the_widest_the_narrowest_then_the_smallest_per_type():
    events = [
        _event("job", a=1, b=2, c=3),                  # widest shape
        _event("job", a=1, b=2, c=3, d=None) | {"x": 1},  # wider still: an extra top-level field
        _event("job"),                                 # narrowest
        _event("job", a=1),
        _event("job", a=1, b=2),
        _event("job", a=1, b="a much longer value than the others"),  # same shape as a=1,b=2 but longer: dropped
        _event("job", z="zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"),  # another shape, but the largest: over PER_TYPE
        _event("ping"),
    ]
    out = record.samples(events)
    assert list(out) == ["job", "ping"]
    job = out["job"]
    assert len(job) == record.PER_TYPE
    assert job[0] == events[1] and job[1] == events[2]
    assert job[2:] == [events[3], events[4]]
    assert out["ping"] == [events[7]]


def test_samples_prefer_the_shortest_payload_for_a_shape():
    long, short = _event("t", a="long value"), _event("t", a="s")
    assert record.samples([long, short]) == {"t": [short]}
    assert record.samples([short, long]) == {"t": [short]}


def test_shapes_list_each_fields_types_and_how_often_it_appears():
    events = [
        {"type": "job", "id": 1, "data": {"state": "run", "usage": {"tokens": 3}}},
        {"type": "job", "id": "2", "data": {"state": None}},
        {"type": "ping", "data": None},
    ]
    assert record.shapes(events) == (
        "job (2)\n"
        "  @id: int|str [2/2]\n"
        "  @type: str [2/2]\n"
        "  state: NoneType|str [2/2]\n"
        "  usage: dict [1/2]\n"
        "  usage.tokens: int [1/2]\n"
        "ping (1)\n"
        "  @type: str [1/1]\n"
    )


def test_main_needs_the_events_folder(capsys):
    assert record.main([]) == 2
    assert "record_event_samples.py" in capsys.readouterr().err


def test_main_writes_the_samples_file(tmp_path, monkeypatch):
    target = tmp_path / "sse_event_samples.json"
    monkeypatch.setattr(record, "SAMPLES", target)
    _write_events(tmp_path / "events", [_event("b", n=1), _event("a")])
    assert record.main([str(tmp_path / "events")]) == 0
    text = target.read_bytes().decode("utf-8")
    assert "\r" not in text and text.endswith("\n")
    assert json.loads(text) == {"a": [_event("a")], "b": [_event("b", n=1)]}


def test_main_shapes_prints_instead_of_writing(tmp_path, monkeypatch, capsys):
    target = tmp_path / "sse_event_samples.json"
    monkeypatch.setattr(record, "SAMPLES", target)
    _write_events(tmp_path / "events", [_event("a", n=1)])
    assert record.main([str(tmp_path / "events"), "--shapes"]) == 0
    assert capsys.readouterr().out == "a (1)\n  @type: str [1/1]\n  n: int [1/1]\n"
    assert not target.exists()
