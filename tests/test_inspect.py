"""Tests for the `inspect` command (fyp2mp3.cli, _cmd_inspect).

These test files declare only their scenario-specific logic, importing the
shared steps, fixtures and assertions from ``tests/steps.py``:

* steps / helpers : run_inspect(_json), seed_mixed_folder, embed_frame, ...
* fixtures        : prepared_data, to_test
* assertions      : assert_inspect_single, assert_inspect_dir

Every test runs the real CLI `inspect` logic against a fresh copy of the
pristine `init` folder -> `to_test`, so the original is never mutated.
`inspect` is fully offline (it only reads embedded metadata), so no mocks are
needed — unlike the `retag` tests which must stub the YouTube lookup.

Each test is tagged with the ``case(case_id, description, *tags)`` decorator so
the run report (``tests/test_report.md``) can identify it by name.
"""
from pathlib import Path

from steps import (
    INIT_EXPECTED,
    assert_inspect_dir,
    assert_inspect_single,
    assert_rc_ok,
    case,
    embed_frame,
    first_mp3,
    run_inspect,
    run_inspect_json,
    seed_mixed_folder,
    # fixtures (imported so pytest discovers them in this module)
    to_test,
    prepared_data,
)


@case("inspect.single.json",
      "a single file parses to a JSON record with the expected tags",
      "inspect", "positive", "json")
def test_inspect_single_json(to_test, capsys):
    f = first_mp3(to_test)
    data = run_inspect_json(str(f), capsys=capsys)
    assert_inspect_single(data, str(f))

    # Standard tags surfaced under friendly keys.
    assert data["title"] == "Trap House"
    assert data["artist"] == "Gucci Mane"
    assert data["album"] == "Trap House"
    assert data["genre"] == "Rap"
    # Raw id3 alias keys are also exposed (machine-friendly).
    assert data["tit2"] == "Trap House"
    assert data["tpe1"] == "Gucci Mane"
    # Artwork + ID3 version reported.
    assert data["artwork"]
    assert data["id3v2"] == "2.3.0"
    # The pristine init copy carries no fyp2mp3 frame yet.
    assert "fyp2mp3" not in data


@case("inspect.single.text",
      "text output shows the tags and hides the raw id3 alias keys",
      "inspect", "positive", "text")
def test_inspect_single_text(to_test, capsys):
    f = first_mp3(to_test)
    assert_rc_ok(run_inspect(str(f)))
    out, _err = capsys.readouterr()
    assert f"[{f}]" in out
    assert "    title: Trap House" in out
    assert "    artist: Gucci Mane" in out
    # Raw alias keys are hidden from the human view.
    assert "tit2:" not in out
    assert "tpe1:" not in out


@case("inspect.dir.json",
      "a folder inspects to a list of per-file records",
      "inspect", "positive", "json", "folder")
def test_inspect_dir_json(to_test, capsys):
    data = run_inspect_json(str(to_test), capsys=capsys)
    assert_inspect_dir(data, count=1)
    rec = data[0]
    assert rec["file"] == INIT_EXPECTED
    assert rec["path"].endswith(INIT_EXPECTED)
    assert rec["title"] == "Trap House"


@case("inspect.dir.text",
      "folder text output lists each file under its own [name] header",
      "inspect", "positive", "text", "folder")
def test_inspect_dir_text(to_test, capsys):
    assert_rc_ok(run_inspect(str(to_test)))
    out, _err = capsys.readouterr()
    assert f"[{INIT_EXPECTED}]" in out
    assert "    title: Trap House" in out


@case("inspect.embedded-frame",
      "an embedded fyp2mp3 frame is surfaced in the JSON output",
      "inspect", "positive", "fyp2mp3-frame")
def test_inspect_shows_embedded_frame(to_test, capsys):
    f = first_mp3(to_test)
    embed_frame(f, vid="TAGGED000001")  # add the machine-readable fyp2mp3 frame
    data = run_inspect_json(str(f), capsys=capsys)
    assert_inspect_single(data, str(f))
    assert data["fyp2mp3"]["id"] == "TAGGED000001"
    assert data["fyp2mp3"]["source"] == "retag"


@case("inspect.embedded-frame.text",
      "an embedded fyp2mp3 frame is rendered inline in the text output",
      "inspect", "positive", "fyp2mp3-frame", "text")
def test_inspect_shows_embedded_frame_in_text(to_test, capsys):
    f = first_mp3(to_test)
    embed_frame(f, vid="TAGGED000001")
    assert_rc_ok(run_inspect(str(f)))
    out, _err = capsys.readouterr()
    assert "    fyp2mp3: " in out
    assert "TAGGED000001" in out


@case("inspect.mixed.folder",
      "a folder with tagged/untagged files reports each state distinctly",
      "inspect", "positive", "mixed-state", "folder")
def test_inspect_mixed_folder(to_test, capsys):
    paths = seed_mixed_folder(to_test)
    data = run_inspect_json(str(to_test), capsys=capsys)
    assert len(data) == 3
    by_name = {rec["file"]: rec for rec in data}

    # The explicitly tagged copy surfaces its fyp2mp3 frame.
    assert by_name[Path(paths["tagged"]).name]["fyp2mp3"]["id"] == "TAGGED000001"
    # The [VIDEO_ID] copy: filename carries an id, but no embedded frame yet.
    assert "fyp2mp3" not in by_name[Path(paths["vid_id"]).name]
    # The plain untagged copy: standard tags, no frame.
    assert "fyp2mp3" not in by_name[Path(paths["plain"]).name]


@case("inspect.missing.file",
      "a nonexistent path errors out (exit 1) and never fabricates tags",
      "inspect", "negative")
def test_inspect_missing_file_yields_empty_record(capsys):
    missing = "/nonexistent/does_not_exist.mp3"
    rc = run_inspect(missing, "--json")
    out, err = capsys.readouterr()
    # Bad input -> exit 1 (README: 1 = no-op / bad input), with a message.
    assert rc == 1
    assert "no such file or directory" in err
    # No JSON is emitted for a path we can't read (never a fabricated success).
    assert out.strip() == ""