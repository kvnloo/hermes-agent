"""``complete.path`` when a listed entry has no relative form under the session root."""

import pytest

from tui_gateway import server


@pytest.mark.platforms("windows")
def test_listing_on_another_drive_returns_absolute_paths(tmp_path):
    (tmp_path / "notes.txt").write_text("x")
    other_drive = "Y:\\" if tmp_path.drive.upper() == "Z:" else "Z:\\"
    folder = tmp_path.as_posix()

    items = server._path_completion_items(f"@file:{folder}/", other_drive, None, True)

    assert [item["text"] for item in items] == [f"@file:{folder}/notes.txt"]
