import os

import pytest

from tools.skill_lock import _inside, command_refusal


@pytest.fixture
def locked_home(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    skill = home / 'skills' / 'locked'
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text('locked', encoding='utf-8')
    monkeypatch.setenv('HERMES_HOME', str(home))
    from tools.skill_usage import set_locked
    assert set_locked('locked', True)
    return home


@pytest.mark.skipif(os.name != 'nt', reason='Windows path semantics')
def test_case_insensitive_containment(locked_home):
    root = str(locked_home / 'skills' / 'locked')
    assert _inside(root.upper() + os.sep + 'SKILL.md', root.lower())
    assert not _inside(root + '-other', root)


@pytest.mark.parametrize('command', [
    'Remove-Item -Recurse {target}',
    'Set-Content -Path {target} -Value x',
    'Add-Content {target} x',
    'Out-File {target}',
    'Copy-Item {source} {target}',
    'Move-Item {source} {target}',
    'New-Item {target}',
    'Rename-Item {target} renamed',
    'del {target}', 'erase {target}', 'copy {source} {target}',
    'move {source} {target}', 'ren {target} renamed',
    'robocopy {source} {target}', 'xcopy {source} {target}', 'icacls {target}',
])
def test_windows_write_verbs_refused(locked_home, command):
    target = (locked_home / 'skills' / 'locked' / 'SKILL.md').as_posix()
    assert command_refusal(command.format(target=target, source='outside'), str(locked_home))


def test_copy_from_locked_skill_is_allowed(locked_home):
    source = (locked_home / 'skills' / 'locked' / 'SKILL.md').as_posix()
    assert command_refusal(f'Copy-Item {source} outside', str(locked_home)) is None


@pytest.mark.parametrize('command', [
    'Remove-Item -Recurse -Force {skills}',
    'Copy-Item -Destination {target} -Path outside',
    'robocopy outside {skill} /E',
    'xcopy outside {skill} /E /I /Y',
    'powershell -Command "Remove-Item -Recurse {skill}"',
    'cmd //c "del {target}"',
])
def test_windows_write_forms_refused(locked_home, command):
    skills = locked_home / 'skills'
    command = command.format(skills=skills.as_posix(), skill=(skills / 'locked').as_posix(),
                             target=(skills / 'locked' / 'SKILL.md').as_posix())
    assert command_refusal(command, str(locked_home))


@pytest.mark.parametrize('command', [
    'Copy-Item -Destination outside -Path {skill}',
    'robocopy {skill} outside /E',
    'powershell -Command "Get-Content {skill}/SKILL.md"',
])
def test_windows_reads_from_locked_skill_allowed(locked_home, command):
    skill = (locked_home / 'skills' / 'locked').as_posix()
    assert command_refusal(command.format(skill=skill), str(locked_home)) is None
