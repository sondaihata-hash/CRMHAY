from scripts import run_crm_watchdog as watchdog


def test_watchdog_waits_for_startup_grace_when_server_is_unhealthy(monkeypatch):
    class RunningProcess:
        returncode = None

        def poll(self):
            return self.returncode

    server_process = RunningProcess()
    monkeypatch.setattr(watchdog, 'is_deployment_in_progress', lambda: False)
    monkeypatch.setattr(watchdog, 'is_server_healthy', lambda: False)
    monkeypatch.setattr(watchdog.time, 'monotonic', lambda: 100)

    process, failures, started_at = watchdog.supervise_once(
        server_process,
        0,
        100,
    )

    assert process is server_process
    assert failures == 0
    assert started_at == 100


def test_watchdog_restarts_a_running_server_after_repeated_health_failures(monkeypatch):
    class FakeProcess:
        pid = 123
        returncode = None

        def poll(self):
            return self.returncode

    server_process = FakeProcess()
    stopped = []
    logs = []
    monkeypatch.setattr(watchdog, 'is_deployment_in_progress', lambda: False)
    monkeypatch.setattr(watchdog, 'is_server_healthy', lambda: False)
    monkeypatch.setattr(watchdog, 'stop_server', lambda process: stopped.append(process))
    monkeypatch.setattr(watchdog, 'write_log', logs.append)
    monkeypatch.setattr(watchdog.time, 'monotonic', lambda: 1000)

    process, failures, started_at = watchdog.supervise_once(
        server_process,
        1,
        100,
    )
    assert process is server_process
    assert failures == 2
    assert started_at == 100

    process, failures, started_at = watchdog.supervise_once(
        server_process,
        failures,
        100,
    )

    assert stopped == [server_process]
    assert process is None
    assert failures == 0
    assert started_at is None
    assert 'repeated health-check failures' in logs[0]


def test_watchdog_restarts_server_process_that_exited(monkeypatch):
    class ExitedProcess:
        pid = 123
        returncode = 1

        def poll(self):
            return self.returncode

    class ReplacementProcess:
        pid = 456

    replacement = ReplacementProcess()
    logs = []
    monkeypatch.setattr(watchdog, 'is_deployment_in_progress', lambda: False)
    monkeypatch.setattr(watchdog, 'is_server_healthy', lambda: False)
    monkeypatch.setattr(watchdog, 'start_server', lambda: replacement)
    monkeypatch.setattr(watchdog, 'write_log', logs.append)
    monkeypatch.setattr(watchdog.time, 'monotonic', lambda: 200)

    process, failures, started_at = watchdog.supervise_once(
        ExitedProcess(),
        0,
        100,
    )

    assert process is replacement
    assert failures == 0
    assert started_at == 200
    assert 'exited with code 1' in logs[0]


def test_watchdog_does_not_restart_during_deployment(monkeypatch):
    server_process = object()
    monkeypatch.setattr(watchdog, 'is_deployment_in_progress', lambda: True)
    monkeypatch.setattr(
        watchdog,
        'is_server_healthy',
        lambda: (_ for _ in ()).throw(AssertionError('health check should be skipped')),
    )

    result = watchdog.supervise_once(server_process, 2, 100)

    assert result == (server_process, 2, 100)
