"""An approval answered on another surface withdraws the pending-controls card.

The Discord/Slack button and typed /approve paths resolve the gate entry
directly; only approval.respond and session commands called snapshot, so a
Desktop card for the same session stayed open after the command had run.
"""
import threading
from types import SimpleNamespace

import pytest

import gateway.session_pending_controls as spc
from approval.gate import resolve_gateway_approval
from approval.gateway_wait import _await_gateway_decision
from gateway.config import Platform
from gateway.run_turn_runner import TurnRunner


def _controls(monkeypatch):
    published = []
    observers = {}
    active = [{'request_id': 'a1'}]
    monkeypatch.setattr(spc, 'observe_gateway_settle',
                        lambda route, prompt_id, callback: observers.update({prompt_id: callback}) or True)
    monkeypatch.setattr(spc, 'list_gateway_approvals', lambda route: list(active))
    events = SimpleNamespace(
        lock=threading.RLock(),
        publish=lambda session_id, payload, event_type=None: published.append(event_type))
    controls = spc.PendingControls(events)
    controls.register('s', 'route', 1, {'request_id': 'a1', 'command': 'ls', 'description': 'list'})
    return controls, published, observers, active


def test_external_answer_publishes_approval_settled(monkeypatch):
    controls, published, observers, active = _controls(monkeypatch)
    active.clear()  # the Discord button resolved the gate entry
    observers['a1']('resolved')
    assert published == ['approval.request', 'approval.settled']
    assert controls.snapshot('s', 1) == ()
    assert published.count('approval.settled') == 1


def test_respond_then_settle_publishes_settled_once(monkeypatch):
    controls, published, observers, active = _controls(monkeypatch)

    def resolve(route, choice, request_id=None):
        active.clear()
        return 1

    monkeypatch.setattr(spc, 'resolve_gateway_approval', resolve)
    assert controls.respond('s', 1, 'a1', {'choice': 'once'})['status'] == 'resolved'
    observers['a1']('resolved')  # the wait thread settles after respond's snapshot
    assert published == ['approval.request', 'approval.settled']


@pytest.mark.parametrize('answered', ['during_delivery', 'after_delivery'])
def test_answer_withdraws_card_whether_it_beats_registration_or_not(answered):
    """The turn runner delivers the chat card before registering, so an answer can beat register."""
    published = []
    events = SimpleNamespace(
        lock=threading.RLock(),
        publish=lambda session_id, payload, event_type=None: published.append(event_type))
    controls = spc.PendingControls(events)
    route = f'route-{answered}'
    request = {}

    def answer():
        assert resolve_gateway_approval(route, 'once', request_id=request['id']) == 1

    def deliver_card(data):
        request['id'] = data['request_id']
        if answered == 'during_delivery':
            answer()

    turn = TurnRunner.__new__(TurnRunner)
    turn._ctx = SimpleNamespace(session_key=route, source=SimpleNamespace(platform=Platform.DISCORD))
    turn._render_approval_sync = deliver_card
    turn._approval_owner = (SimpleNamespace(
        check_approval_generation=lambda *a: None,
        sessions={'s': SimpleNamespace(controls=controls)},
        register_approval=lambda sid, gen, key, data, timeout_s=None: controls.register(sid, key, gen, data),
    ), 's', 1)

    def notify(data):
        turn._approval_notify_sync(data)
        if answered == 'after_delivery':
            answer()

    decision = _await_gateway_decision(route, notify, {'command': 'ls', 'description': 'list'})
    assert decision['choice'] == 'once'
    assert published == ['approval.request', 'approval.settled']
