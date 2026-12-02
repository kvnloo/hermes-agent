import json
from pathlib import Path
from unittest.mock import patch

from tools import skills_tool


def test_alias_recovers_when_file_read_recovers_without_stat_change(tmp_path):
    skill = tmp_path / 'alias-dir' / 'SKILL.md'
    skill.parent.mkdir()
    skill.write_text('---\nname: canonical-name\ndescription: test\n---\nbody\n')
    read_text = Path.read_text

    def fail_once_for_skill(path, *args, **kwargs):
        if path == skill:
            raise OSError('transient read error')
        return read_text(path, *args, **kwargs)

    with patch.object(skills_tool, 'SKILLS_DIR', tmp_path):
        with patch.object(Path, 'read_text', fail_once_for_skill):
            assert not json.loads(skills_tool.skill_view('canonical-name'))['success']
        assert json.loads(skills_tool.skill_view('canonical-name'))['success']
