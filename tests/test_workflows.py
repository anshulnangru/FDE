"""The declared workflows are well-formed: every transition stays inside its workflow's states, every state can be
reached, terminal states only leave through an explicit human reopen, and money-related steps are guarded."""

from collections import deque

import pytest

from services.rbac import HUMAN_ROLES
from workflow.definitions import AUDIT, RELEASE, SYSTEM, WORKFLOWS

PERMS = {p for perms in HUMAN_ROLES.values() for p in perms} | {SYSTEM}


@pytest.mark.parametrize("wf", WORKFLOWS.values(), ids=list(WORKFLOWS))
def test_workflow_well_formed(wf):
    for t in wf.transitions:
        assert t.dst in wf.states, (t.action, t.dst)
        assert set(t.src) & set(wf.states), (t.action, t.src)
        assert t.by in PERMS, t.by
        if t.by != SYSTEM:
            assert t.label, f"{t.action} needs a UI label"
    seen, todo = {"received"}, deque(["received"])
    while todo:
        s = todo.popleft()
        for t in wf.allowed(s):
            if t.dst not in seen:
                seen.add(t.dst)
                todo.append(t.dst)
    assert seen == set(wf.states), f"unreachable: {set(wf.states) - seen}"
    for s in wf.terminal:
        assert all(t.by != SYSTEM for t in wf.allowed(s)), "nothing automatic may leave a terminal state"
    for s in wf.states:
        actions = [t.action for t in wf.allowed(s)]
        assert len(actions) == len(set(actions)), f"{s}: ambiguous actions {actions}"


@pytest.mark.parametrize("wf", WORKFLOWS.values(), ids=list(WORKFLOWS))
def test_signoff_and_release_need_a_human_with_separation_of_duties(wf):
    for t in wf.transitions:
        if t.by in (AUDIT, RELEASE, "po.approve") and t.dst in ("approved", "payment_released"):
            assert "human" in t.guards and ({"sod_audit", "sod_release"} & set(t.guards)), t.action
        if t.dst == "payment_released":
            assert "approval_valid" in t.guards
