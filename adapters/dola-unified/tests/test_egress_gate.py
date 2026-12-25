from concurrent.futures import ThreadPoolExecutor

from dola_pool.scheduling.egress_gate import EgressSubmitGate


def test_egress_gate_spaces_same_egress_without_blocking_other_egress():
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    gate = EgressSubmitGate(clock=lambda: now[0], sleeper=sleep)

    assert gate.wait("proxy-a", 3) == 0
    assert gate.wait("proxy-a", 3) == 3
    assert gate.wait("proxy-b", 3) == 0
    assert sleeps == [3]


def test_egress_gate_serializes_concurrent_same_egress_only():
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    gate = EgressSubmitGate(clock=lambda: now[0], sleeper=sleep)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda key: gate.wait(key, 2), ["shared", "shared"]))
    assert sorted(results) == [0, 2]
    assert len(sleeps) == 1
    # A separate egress starts immediately even after the shared egress has paced.
    assert gate.wait("separate", 2) == 0
