"""Setups and backups: what's saved, and that loading one puts the folder back as it was."""
import json
import os

from iridia.setups import Setups


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f)


def _read(path):
    with open(path) as f:
        return json.load(f)


def test_a_backup_brings_back_exactly_what_was_there(tmp_path):
    d = str(tmp_path)
    _write(f"{d}/config.json", {"devices": {"A": {}}})
    _write(f"{d}/gui.json", {"ui_size": "large"})
    _write(f"{d}/calibration/Mine.json", {"r": 1})
    s = Setups(d, "1.3.0")
    bid = s.backup("test")
    # things change after the backup: edits, a new file, a new profile, a removed file
    _write(f"{d}/config.json", {"devices": {"B": {}}})
    _write(f"{d}/layout.json", {"strips": []})
    _write(f"{d}/calibration/Later.json", {"r": 2})
    os.remove(f"{d}/gui.json")
    assert s.load_backup(bid) is None
    assert _read(f"{d}/config.json") == {"devices": {"A": {}}}
    assert _read(f"{d}/gui.json") == {"ui_size": "large"}
    assert not os.path.exists(f"{d}/layout.json")                  # didn't exist then
    assert sorted(os.listdir(f"{d}/calibration")) == ["Mine.json"]
    # loading made a backup of the state it replaced, so that can be undone too
    assert len(s.list_backups()) == 2


def test_an_old_setup_file_only_writes_what_it_holds(tmp_path):
    d = str(tmp_path)
    _write(f"{d}/config.json", {"devices": {}})
    _write(f"{d}/layout.json", {"strips": [1]})
    _write(f"{d}/calibration/Mine.json", {"r": 1})
    s = Setups(d)
    old = {"iridia_setup": 1, "name": "old", "files": {"config.json": {"devices": {"X": {}}}}, "calibration": {}}
    assert s.restore(old) is None
    assert _read(f"{d}/config.json") == {"devices": {"X": {}}}
    assert os.path.exists(f"{d}/layout.json") and os.path.exists(f"{d}/calibration/Mine.json")
    assert s.restore({"nope": 1}) and s.restore({"iridia_setup": 1, "files": {"config.json": []}})


def test_named_setups_round_trip(tmp_path):
    d = str(tmp_path)
    _write(f"{d}/config.json", {"devices": {"A": {}}})
    s = Setups(d)
    assert s.save("Desk") is None and s.save("Desk", overwrite=False)
    assert s.save("../evil")                                         # not a valid name
    assert s.rename("Desk", "Desk 2") is None and [x["name"] for x in s.list()] == ["Desk 2"]
    out = str(tmp_path / "export.json")
    assert s.export_to("Desk 2", out) is None
    name, err = s.import_from(out)
    assert err is None and name == "Desk 2 (2)"


def test_a_setup_name_cant_reach_outside_the_setups_folder(tmp_path):
    d = str(tmp_path)
    _write(f"{d}/config.json", {"devices": {"A": {}}})
    s = Setups(d)
    assert s.delete("../config") and os.path.exists(f"{d}/config.json")
    assert s.rename("../config", "Moved") and os.path.exists(f"{d}/config.json")
    assert s.load("../config") and s.export_to("../config", str(tmp_path / "out.json"))
    assert not os.path.exists(tmp_path / "out.json")


def test_canvas_layout_copies_go_in_and_out_of_a_setup(tmp_path):
    s = Setups(str(tmp_path))
    d = tmp_path / "canvas-layouts"
    d.mkdir()
    (d / "ab12cd34.json").write_text('{"strips": []}')
    (d / "notes.json").write_text("{}")
    (tmp_path / "config.json").write_text("{}")
    data = s.capture("x")
    assert data["canvas_layouts"] == {"ab12cd34": {"strips": []}}
    (d / "ab12cd34.json").write_text('{"strips": [1]}')
    (d / "deadbeef.json").write_text("{}")
    assert s.restore(data) is None
    assert (d / "ab12cd34.json").read_text().strip().replace(" ", "").replace("\n", "") == '{"strips":[]}'
    assert not (d / "deadbeef.json").exists() and (d / "notes.json").exists()


def test_library_patterns_are_backed_up_and_only_missing_ones_restored(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "aabbccdd.gif").write_bytes(b"GIF-A")
    (lib / "aabbccdd.png").write_bytes(b"PNG-A")
    (lib / "library.json").write_text('{"items": [{"id": "aabbccdd", "name": "A", "file": "aabbccdd.gif"}]}')
    s = Setups(str(tmp_path / "cfg"), lib_dir=str(lib))
    data = s.capture("x")
    (lib / "aabbccdd.gif").unlink()
    (lib / "aabbccdd.png").unlink()
    (lib / "library.json").write_text('{"items": [{"id": "11223344", "name": "B", "file": "11223344.gif"}]}')
    assert s.restore(data) is None
    assert (lib / "aabbccdd.gif").read_bytes() == b"GIF-A" and (lib / "aabbccdd.png").read_bytes() == b"PNG-A"
    import json
    assert sorted(i["id"] for i in json.loads((lib / "library.json").read_text())["items"]) == ["11223344", "aabbccdd"]


def test_an_old_setup_without_layouts_keeps_your_layout_copies(tmp_path):
    s = Setups(str(tmp_path))
    d = tmp_path / "canvas-layouts"
    d.mkdir()
    (d / "ab12cd34.json").write_text("{}")
    old = {"iridia_setup": 1, "complete": True, "files": {"config.json": {}}}     # saved before the canvas existed
    assert s.restore(old) is None and (d / "ab12cd34.json").exists()


def test_a_damaged_library_entry_does_not_stop_a_restore(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "library.json").write_text('{"items": [null, {"id": "aabbccdd", "name": "A", "file": "aabbccdd.gif"}]}')
    (lib / "aabbccdd.gif").write_bytes(b"G")
    (tmp_path / "config.json").write_text("{}")
    s = Setups(str(tmp_path), lib_dir=str(lib))
    data = s.capture("x")
    assert list(data["canvas_library"]["files"]) == ["aabbccdd.gif"]
    data["canvas_library"]["index"]["items"].append(5)
    (tmp_path / "config.json").write_text('{"changed": 1}')
    assert s.restore(data) is None and json.loads((tmp_path / "config.json").read_text()) == {}
