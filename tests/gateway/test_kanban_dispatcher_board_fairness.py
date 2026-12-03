"""A shared host-wide spawn budget must not starve the boards that tick last (z0live, 12-03)."""
from contextlib import closing
from types import SimpleNamespace

from gateway.kanban_watchers_dispatcher import _DispatcherSettings, _KanbanDispatcher


def _settings(**kw):
    base = dict(interval=60.0, max_spawn=None, max_in_progress=1, failure_limit=2, stale_timeout_seconds=0,
                reconcile_orphans=False, default_assignee=None, max_in_progress_per_profile=None)
    return _DispatcherSettings(**{**base, **kw})


def test_every_board_gets_a_first_turn_within_one_cycle():
    kb = SimpleNamespace(DEFAULT_BOARD="default",
                         list_boards=lambda include_archived=False: [{"slug": s} for s in ("default", "gev", "z0live")])
    d = _KanbanDispatcher(kb, _settings())
    d.tick_once_for_board = lambda slug, **_hold: slug
    firsts = [d.tick_once()[0][0] for _ in range(3)]
    assert sorted(firsts) == ["default", "gev", "z0live"]
    # every tick still visits every board exactly once
    assert sorted(slug for slug, _ in d.tick_once()) == ["default", "gev", "z0live"]


def test_no_boards_is_a_noop():
    kb = SimpleNamespace(DEFAULT_BOARD="default", list_boards=lambda include_archived=False: [])
    assert _KanbanDispatcher(kb, _settings()).tick_once() == []


def test_z0live_is_claimed_while_default_has_a_standing_backlog(tmp_path, monkeypatch):
    """Cap 1 shared by two boards; default always has work. Before rotation z0live was never reached."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.kanban_db_connect import connect

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    for name in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: None)
    monkeypatch.setattr(kbd, "_default_spawn", lambda task, workspace, board=None: None)
    monkeypatch.setattr(kbd, "dispatch_hold_reason", lambda: None, raising=False)
    monkeypatch.setattr(kbd, "_darwin_swap_pressure", lambda: None)
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "ok")
    kb.create_board("z0live")

    def add(board, n):
        with closing(connect(board=board)) as conn:
            ids = [kb.create_task(conn, title=f"{board} {i}", assignee="tek") for i in range(n)]
            kb.recompute_ready(conn)
        return ids

    add("default", 6)
    z_ids = add("z0live", 1)

    d = _KanbanDispatcher(kb, _settings(max_in_progress=1))
    claimed_z = False
    for _ in range(4):
        d.tick_once()
        # the one running worker finishes between ticks, freeing the single slot
        for board in ("default", "z0live"):
            with closing(connect(board=board)) as conn:
                for row in conn.execute("SELECT id FROM tasks WHERE status='running'").fetchall():
                    conn.execute("UPDATE tasks SET status='done', claim_lock=NULL WHERE id=?", (row["id"],))
                    conn.commit()
        with closing(connect(board="z0live")) as conn:
            st = conn.execute("SELECT status FROM tasks WHERE id=?", (z_ids[0],)).fetchone()["status"]
        claimed_z = claimed_z or st != "ready"
    assert claimed_z, "z0live's ready card was never claimed while default kept a backlog"
