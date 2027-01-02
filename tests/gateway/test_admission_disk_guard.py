"""New gateway input is refused before commit while the shared disk gate reads critical (#158790).

Before: SessionAuthority admitted turns into a critically full volume; each then paid for model
calls and failed at append_message, _persist_session, lease release and settlement.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from gateway.platforms.event import MessageEvent
from gateway.session_contract import Submission
from gateway.session_ingress import admit_message
from persistence.core.errors import AuthorityRefusal
from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit

pytestmark = pytest.mark.real_disk_guard


def _unreachable_free_mb(path: Path) -> int:
    return (shutil.disk_usage(path).free // (1024 * 1024)) + 1024


def _set_floor(home: Path, free_mb: int | None, used_percent: float | None = None) -> None:
    lines = ["runtime:"]
    lines.append(f"  disk_critical_free_mb: {0 if free_mb is None else free_mb}")
    if used_percent is not None:
        lines.append(f"  disk_critical_used_percent: {used_percent}")
    (home / "config.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_submit_is_refused_storage_unavailable_and_nothing_is_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    _set_floor(tmp_path, 0)  # healthy / disabled baseline
    with db:
        assert (await _submit(authority, "before")).status == "queued"

        _set_floor(tmp_path, _unreachable_free_mb(tmp_path))
        with pytest.raises(AuthorityRefusal) as refused:
            await _submit(authority, "during")
        assert refused.value.reason == "storage_unavailable"
        assert refused.value.field == "disk"
        assert "disk" in (refused.value.detail or "").lower()
        assert [r.request_id for r in authority.persistence.admissions.list(session_id="s")] == ["before"]

        # Space recovered (or threshold restored): the exact same request_id admits cleanly.
        _set_floor(tmp_path, 0)
        assert (await _submit(authority, "during")).status == "queued"


@pytest.mark.asyncio
async def test_messaging_input_gets_one_plain_disk_full_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)

    async def admit_native(event):
        return await authority.submit(ACTOR, Submission(event.text, REF, {"text": event.text}, "queue"))

    monkeypatch.setattr(authority, "admit_native", admit_native)
    _set_floor(tmp_path, 0)
    with db:
        await _submit(authority, "seed")
        _set_floor(tmp_path, _unreachable_free_mb(tmp_path))
        reply = await asyncio.wait_for(
            admit_message(
                authority,
                MessageEvent(text="hello", source=authority.sessions["s"].source),
            ),
            timeout=1.0,
        )
        assert isinstance(reply, str)
        assert "disk space" in reply.lower()
        assert "not saved" in reply.lower()


@pytest.mark.asyncio
async def test_admit_native_refuses_before_prepare_native_on_critical_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    _set_floor(tmp_path, _unreachable_free_mb(tmp_path))

    prepare_calls = []

    async def boom_prepare(*_a, **_k):
        prepare_calls.append(True)
        raise AssertionError("prepare_native must not run when disk gate refuses")

    monkeypatch.setattr("gateway.session_envelope.prepare_native", boom_prepare)
    with db:
        with pytest.raises(AuthorityRefusal) as refused:
            await authority.admit_native(
                MessageEvent(text="hello", source=authority.sessions["s"].source)
            )
        assert refused.value.reason == "storage_unavailable"
        assert refused.value.field == "disk"
        assert prepare_calls == []
