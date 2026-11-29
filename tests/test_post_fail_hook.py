"""The ``post-fail`` hook (#27): environment, payload, timeouts, recursion, failure isolation."""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from notice_route.gateway import SYSTEM_TZ_DIRS, Gateway
from tests.alerts_support import MakeHook, Setup, hook_errors, hooks_config
from tests.fakes import alive
from tests.flush_support import checked_log
from tests.send_support import CANARY, Rig

_HAVE_ZONES = any((Path(d) / "America" / "New_York").is_file() for d in SYSTEM_TZ_DIRS)
if not _HAVE_ZONES and os.environ.get("CI"):
    pytest.fail("CI needs a system time zone database", pytrace=False)
pytestmark = [
    pytest.mark.skipif(not _HAVE_ZONES, reason="no system time zone database"),
    pytest.mark.usefixtures("send_environment"),
]


def with_hooks(rig: Rig, *hooks: Any, **kw: Any) -> Setup:
    return Setup(rig, **hooks_config(*hooks, **kw))


def test_the_hook_gets_the_payload_on_stdin_and_the_documented_environment(
    rig: Rig, make_hook: MakeHook
) -> None:
    h = make_hook()
    s = with_hooks(rig, h)
    s.fail("boom", extra=("--label", "team=a"))
    leak = rig.tmp_path / "inheritable-file"
    leak_fd = os.open(leak, os.O_RDWR | os.O_CREAT, 0o600)
    os.set_inheritable(leak_fd, True)  # a descriptor a careless child would inherit
    try:
        code, _, err = s.flush()
    finally:
        os.close(leak_fd)
    assert (code, err) == (0, "")
    (run,) = h.runs()
    payload = json.loads(run["stdin"])
    assert hook_errors(payload) == []
    assert payload == {
        "tool": "notice-route", "hook": "post-fail", "object_type": "destination",
        "object_id": "chat", "event_id": 1, "labels": ["team=a"], "code": "credential_invalid",
        "outcome": "failed", "attempts": 1, "notification_source": "s",
        "notification_level": "info", "kind": "slack-notice",
    }  # fmt: skip
    shell_added = {"PWD", "SHLVL", "_", "OLDPWD"}  # what sh itself puts in its children's env
    assert set(run["env"]) - shell_added == {
        "PATH", "LANG", "LC_ALL", "NOTICE_ROUTE_HOOK", "NOTICE_ROUTE_ID",
        "NOTICE_ROUTE_OBJECT_TYPE",
    }  # fmt: skip
    assert run["env"]["NOTICE_ROUTE_HOOK"] == "post-fail"
    assert run["env"]["NOTICE_ROUTE_ID"] == "chat"
    assert run["env"]["NOTICE_ROUTE_OBJECT_TYPE"] == "destination"
    assert run["argv"] == []  # nothing of the payload on the command line
    assert run["cwd"] == "/"
    # no descriptor of the router or the test reaches the hook, whatever the interpreter opens
    # for itself: the inheritable file, the state and the temporary directories are not listed
    targets = list(run["fd_targets"].values())
    assert str(leak) not in targets
    assert not [t for t in targets if t.startswith((str(rig.tmp_path), str(rig.home)))], targets
    assert run["pgid"] == run["sid"] != os.getsid(0)  # a session and group of its own
    assert "credential_invalid" not in json.dumps(run["env"])


def test_the_environment_of_the_router_does_not_reach_the_hook(
    rig: Rig, make_hook: MakeHook
) -> None:
    h = make_hook()
    s = with_hooks(rig, h)
    s.fail("boom")
    s.flush(env={"CANARY_VALUE_XYZ": CANARY, "OPS_CRED": CANARY, "PATH": "/usr/bin:/bin"})
    assert CANARY not in json.dumps(h.runs()[0]["env"])


def test_hook_env_is_exactly_the_allow_list(rig: Rig) -> None:
    from notice_route.hooks import hook_env

    gw = rig.gateway(env={"PATH": "/usr/bin:/bin", "LANG": "de_DE.ISO-8859-1", "HOME": "/x",
                          "NOTICE_ROUTE_ID": "forged", "OPS_CRED": "v"})  # fmt: skip
    assert hook_env(gw, "chat") == {
        "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
        "NOTICE_ROUTE_HOOK": "post-fail", "NOTICE_ROUTE_ID": "chat",
        "NOTICE_ROUTE_OBJECT_TYPE": "destination",
    }  # fmt: skip


def test_each_surfaced_row_runs_each_hook_once(rig: Rig, make_hook: MakeHook) -> None:
    a, b = make_hook("a"), make_hook("b")
    s = with_hooks(rig, a, b)
    s.fail("one")
    s.behave("other_fault")
    s.fail("two")
    s.flush()
    s.flush()
    assert [len(x.runs()) for x in (a, b)] == [2, 2]
    assert sorted(json.loads(r["stdin"])["code"] for r in a.runs()) == [
        "credential_invalid", "other_fault",
    ]  # fmt: skip


def test_no_hook_configured_runs_nothing_and_still_takes_the_row(rig: Rig) -> None:
    s = Setup(rig)
    s.fail("boom")
    assert s.flush()[0] == 0 and s.surfaced()[0][4] == 1


def test_a_hook_for_an_alerts_own_failure_runs_but_no_alert_is_routed(
    rig: Rig, make_hook: MakeHook
) -> None:
    h = make_hook()
    s = with_hooks(rig, h)
    s.ops.set(
        exit=12,
        stdout=json.dumps(
            {"error": {"code": "credential_invalid", "retryable": False, "unknown_outcome": False}}
        ),
    )
    s.fail("boom")
    s.flush()
    s.flush()
    sources = [json.loads(r["stdin"])["notification_source"] for r in h.runs()]
    assert sources == ["s", "notice-route"] and len(s.alerts()) == 1


def test_a_failing_hook_never_changes_the_result(rig: Rig, make_hook: MakeHook) -> None:
    h = make_hook(exit=3)
    s = with_hooks(rig, h)
    s.fail("boom")
    code, doc, err = s.flush()
    assert code == 0 and doc["outcome"] == "ok"
    assert err.count("a post-fail hook failed (nonzero_exit)") == 1
    assert len(s.ops.events("invoke")) == 1  # the alert was delivered regardless


def test_a_hook_that_cannot_be_started_is_a_warning_only(rig: Rig) -> None:
    s = Setup(rig, hooks={"post-fail": [{"cmd": "/nonexistent/hook-command"}]})
    s.fail("boom")
    code, _, err = s.flush()
    assert code == 0 and "a post-fail hook failed (nonzero_exit)" in err  # sh: not found, 127


def _speed_up_once_started(rig: Rig, hook: Any, rate: float) -> None:
    """Set the rig clock's rate once the hook has ignored TERM and spawned its descendant."""
    try:
        hook.wait_for("grandchild", timeout=10)
    finally:
        rig.clock.rate = rate


def test_a_hook_is_killed_at_its_timeout_and_the_result_is_unchanged(
    rig: Rig, make_hook: MakeHook
) -> None:
    # A hook that starts slowly (a cold interpreter on a loaded machine) must still get to set up
    # before the clock is sped up: the clock runs at its real rate until the hook has ignored TERM
    # and spawned its descendant (the "grandchild" record), then the rate becomes 50x. Changing
    # RigClock.rate rescales all time since the rig was created, so the clock jumps forward and
    # the 2 s deadline is already past at the switch. The test proves the hook is killed once its
    # timeout has elapsed, whatever it ignores; it makes no per-second arithmetic claim.
    h = make_hook(
        start_delay=0.3, sleep=25, ignore_term=True, grandchild={"lifetime": 25, "hold": True}
    )
    s = with_hooks(rig, h, timeout="2s")
    s.fail("boom")
    speeder = threading.Thread(target=_speed_up_once_started, args=(rig, h, 50.0), daemon=True)
    speeder.start()
    t0 = time.monotonic()
    try:
        code, _, err = s.flush()
    finally:
        speeder.join(timeout=15)
    assert not speeder.is_alive()
    h.wait_for("grandchild")
    assert code == 0 and "a post-fail hook failed (timeout)" in err
    assert time.monotonic() - t0 < 10
    run = h.wait_for("run")
    assert not alive(run["pid"], run["start"])  # the TERM-ignoring hook was SIGKILLed
    assert "exit" not in [r["event"] for r in h.records()]
    assert len(s.ops.events("invoke")) == 1


def test_a_hook_with_too_much_output_is_killed(rig: Rig, make_hook: MakeHook) -> None:
    h = make_hook(stdout_bytes=300_000, sleep=20)
    s = with_hooks(rig, h)
    s.fail("boom")
    code, _, err = s.flush()
    assert code == 0 and "a post-fail hook failed (overflow)" in err
    assert not alive(h.runs()[0]["pid"], h.runs()[0]["start"])


def test_a_setsid_grandchild_holding_the_pipes_does_not_hold_flush(
    rig: Rig, make_hook: MakeHook
) -> None:
    rig.clock.rate = 20.0
    h = make_hook(grandchild={"lifetime": 25, "hold": True})
    s = with_hooks(rig, h)
    s.fail("boom")
    t0 = time.monotonic()
    code, _, _ = s.flush()
    assert code == 0 and time.monotonic() - t0 < 10


def test_a_hook_that_calls_send_or_flush_is_refused_with_hook_recursion(
    rig: Rig, make_hook: MakeHook
) -> None:
    h = make_hook(call_router=["send", "--stdin-json", "--json"])
    s = with_hooks(rig, h)
    s.fail("boom")
    s.flush()
    assert h.wait_for("router")["exit"] == 20
    h.set(call_router=["flush", "--json"])
    s.fail("again")
    s.behave("another_fault")
    s.fail("third")
    s.flush()
    assert h.wait_for("router", count=2)["exit"] == 20
    assert rig.query("SELECT COUNT(*) FROM deliveries") == [(5,)]  # the hook added nothing


def test_the_recursion_guard_applies_to_a_flush_started_in_the_router_environment(
    rig: Rig,
) -> None:
    Setup(rig)
    code, out, _ = rig.run("flush", "--json", env={"NOTICE_ROUTE_HOOK": "post-fail"})
    assert code == 20 and json.loads(out)["error"]["reason"] == "hook_recursion"


def test_an_async_hook_is_not_waited_for(rig: Rig, make_hook: MakeHook, tmp_path: Path) -> None:
    marker = tmp_path / "done"
    h = make_hook(sleep=1.5, touch=str(marker))
    s = with_hooks(rig, h, is_async=True)
    s.fail("boom")
    proc = rig.spawn("flush", "--json")
    proc.communicate(timeout=20)
    assert proc.returncode == 0
    assert not marker.exists()  # flush ended first
    assert "exit" not in [r["event"] for r in h.records()]
    run = h.wait_for("run")
    assert alive(run["pid"], run["start"])  # the hook is still running
    h.wait_for("exit", timeout=15)
    assert marker.exists()
    (run,) = h.runs()
    assert set(run["env"]) >= {"NOTICE_ROUTE_HOOK"} and hook_errors(json.loads(run["stdin"])) == []


def test_two_flushers_take_a_surfaced_row_once(rig: Rig, make_hook: MakeHook) -> None:
    h = make_hook(sleep=0.3)
    s = with_hooks(rig, h)
    s.fail("boom")
    first = rig.spawn("flush", "--json")
    second = rig.spawn("flush", "--json")
    for p in (first, second):
        p.communicate(timeout=30)
    assert len(h.runs()) == 1 and len(s.ops.events("invoke")) == 1 and len(s.alerts()) == 1


def test_two_senders_surface_the_same_period_once(rig: Rig) -> None:
    s = Setup(rig)
    body = json.dumps({"message": "x"}).encode()
    procs = [rig.spawn("send", "--stdin-json", "--json", "--source", "s", stdin=body) for _ in "ab"]
    for p in procs:
        p.communicate(timeout=30)
    assert len(s.surfaced()) == 1
    assert rig.query("SELECT COUNT(*) FROM deliveries WHERE surfaced = 1") == [(1,)]


def test_flush_in_a_dry_run_starts_no_hook(rig: Rig, make_hook: MakeHook) -> None:
    h = make_hook()
    s = with_hooks(rig, h)
    s.fail("boom")
    s.flush("--dry-run")
    assert h.runs() == []


class _Raising(Gateway):
    def run(self, *a: Any, **k: Any) -> Any:
        raise OSError("boom")

    def run_detached(self, *a: Any, **k: Any) -> bool:
        raise OSError("boom")


def test_a_gateway_fault_in_a_hook_is_lost_and_never_raised() -> None:
    from notice_route.hooks import run_hook, start_detached
    from notice_route.validate import Hook

    hook = Hook(cmd="/bin/true", timeout=5.0, is_async=False)
    assert run_hook(_Raising(), hook, {"object_id": "chat"}) == "lost"
    assert start_detached(_Raising(), hook, {"object_id": "chat"}) == "spawn_failed"


def test_a_hook_that_raises_does_not_stop_the_later_detached_starts(
    rig: Rig, make_hook: MakeHook, monkeypatch: pytest.MonkeyPatch
) -> None:
    from notice_route import flush as flush_mod

    sync, detached = make_hook("sync"), make_hook("detached")

    def boom(*_a: Any, **_k: Any) -> str | None:
        raise OSError("boom")

    monkeypatch.setattr(flush_mod, "run_hook", boom)
    s = Setup(
        rig,
        hooks={
            "post-fail": [
                {"cmd": sync.cmd, "async": False},
                {"cmd": detached.cmd, "async": True},
            ]
        },
    )
    s.fail("boom")
    code, _, err = s.flush()
    assert code == 0 and err.count("a post-fail hook failed (lost)") == 1
    assert len(s.ops.events("invoke")) == 1
    detached.wait_for("run")
    assert sync.runs() == []


def test_after_a_signal_no_sync_hook_is_started_and_its_row_stays_for_a_later_flush(
    rig: Rig, make_hook: MakeHook, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At least once on the signal path (#92, design C-66): nothing is started, nothing is logged
    and the row is left as it was; the next flush runs it once."""
    from notice_route import flush as flush_mod

    h = make_hook(sleep=0.2)
    s = with_hooks(rig, h, timeout="20s")
    s.fail("boom")
    real = flush_mod._take_surfaced

    def take_then_signal(run: Any, store: Any) -> Any:
        taken = real(run, store)
        run.trap.received = signal.SIGTERM
        return taken

    with monkeypatch.context() as patched:
        patched.setattr(flush_mod, "_take_surfaced", take_then_signal)
        t0 = time.monotonic()
        code, _, err = rig.run("flush", "--json")
        assert code == 128 + signal.SIGTERM and time.monotonic() - t0 < 5
        assert s.ops.events("invoke") == []  # no further call after the signal
        time.sleep(0.5)  # a hook started detached would have run by now
        assert h.runs() == [] and "failed" not in err
        assert s.surfaced()[0][4] == 1  # taken: not lost
        assert [x for x in checked_log(rig) if x["record"] == "hook"] == []
        assert rig.query("SELECT attempts, claimed_by, claim_expires FROM hook_outbox") == [
            (0, None, None)
        ]
    code, _, _ = s.flush()
    assert code == 0 and len(h.runs()) == 1
    assert rig.query("SELECT COUNT(*) FROM hook_outbox") == [(0,)]
    s.flush()
    assert len(h.runs()) == 1  # once


def test_repeated_signals_never_spend_an_attempt(
    rig: Rig, make_hook: MakeHook, monkeypatch: pytest.MonkeyPatch
) -> None:
    from notice_route import flush as flush_mod

    h = make_hook()
    s = with_hooks(rig, h)
    s.fail("boom")
    real = flush_mod._take_surfaced

    def take_then_signal(run: Any, store: Any) -> Any:
        taken = real(run, store)
        run.trap.received = signal.SIGTERM
        return taken

    with monkeypatch.context() as patched:
        patched.setattr(flush_mod, "_take_surfaced", take_then_signal)
        for _ in range(8):  # more than the six attempts of a row
            assert rig.run("flush", "--json")[0] == 128 + signal.SIGTERM
        assert h.runs() == []
        assert rig.query("SELECT attempts FROM hook_outbox") == [(0,)]
    s.flush()
    assert len(h.runs()) == 1 and rig.query("SELECT COUNT(*) FROM hook_outbox") == [(0,)]


def test_a_signal_while_hooks_run_lets_them_finish_and_leaves_the_unclaimed_rows(
    rig: Rig, make_hook: MakeHook, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Judgment call (b) of #92: the pool has 4 threads and 5 rows are due. A signal arrives once
    four hooks run: they finish and their rows go; the fifth was never claimed and is untouched,
    and a later flush runs it exactly once."""
    from notice_route import flush as flush_mod

    hooks = [make_hook(f"h{i}", sleep=0.3) for i in range(5)]
    s = with_hooks(rig, *hooks)
    s.fail("boom")
    seen: list[Any] = []
    started = threading.Barrier(4)
    real_attempt = flush_mod._outbox_attempt
    real_run_hook = flush_mod.run_hook

    def attempt(run: Any, row: Any, hook: Any) -> Any:
        seen.append(run)
        return real_attempt(run, row, hook)

    def run_hook(gateway: Any, hook: Any, payload: Any) -> Any:
        try:
            started.wait(timeout=10)  # all four workers hold a claim
        except threading.BrokenBarrierError:
            pass
        seen[0].trap.received = signal.SIGTERM  # the signal arrives while they run
        return real_run_hook(gateway, hook, payload)

    with monkeypatch.context() as patched:
        patched.setattr(flush_mod, "_outbox_attempt", attempt)
        patched.setattr(flush_mod, "run_hook", run_hook)
        code, _, _ = rig.run("flush", "--json")
    # racy by design: 0 if a destination call began before the signal (hooks are not calls)
    assert code in (0, 128 + signal.SIGTERM)
    ran = [h for h in hooks if len(h.runs()) == 1]
    assert len(ran) == 4  # the running hooks finished
    assert rig.query("SELECT attempts, claimed_by FROM hook_outbox") == [(0, None)]
    (row,) = rig.query("SELECT next_attempt, created_at FROM hook_outbox")
    assert row[0] <= row[1] + 1  # next_attempt is as the row was written
    assert len([x for x in checked_log(rig) if x["record"] == "hook"]) == 4
    s.flush()
    assert [len(h.runs()) for h in hooks] == [1] * 5  # the rest ran once, the others not again
    assert rig.query("SELECT COUNT(*) FROM hook_outbox") == [(0,)]
    s.flush()
    assert [len(h.runs()) for h in hooks] == [1] * 5


def test_the_hooks_are_logged_with_the_observed_result(rig: Rig, make_hook: MakeHook) -> None:
    ok, bad, detached = make_hook("ok"), make_hook("bad", exit=3), make_hook("det")
    s = Setup(
        rig,
        hooks={
            "post-fail": [
                {"cmd": ok.cmd},
                {"cmd": bad.cmd},
                {"cmd": detached.cmd, "async": True},
            ]
        },
    )
    s.fail("boom")
    s.flush()
    detached.wait_for("run")
    found = [x for x in checked_log(rig) if x["record"] == "hook"]
    assert sorted((x["mode"], x["result"]) for x in found) == [
        ("async", "started"), ("sync", "nonzero_exit"), ("sync", "ok"),
    ]  # fmt: skip
    for x in found:
        assert (x["destination"], x["hook"], x["source"]) == ("chat", "post-fail", None)
