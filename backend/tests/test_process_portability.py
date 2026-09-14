"""Process shutdown must work without POSIX-only signal constants on Windows."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentdesk.runtime import codexserver, localengine


@pytest.mark.parametrize('module', [codexserver, localengine])
def test_windows_graceful_and_forced_stop_without_sigkill(monkeypatch, module):
    monkeypatch.setattr(module, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(module, 'signal', SimpleNamespace(SIGTERM=15))
    proc = Mock()
    module._terminate_group(proc, 15)
    proc.terminate.assert_called_once_with()
    module._terminate_group(proc, None)
    proc.kill.assert_called_once_with()


@pytest.mark.parametrize('module', [codexserver, localengine])
def test_posix_forced_stop_targets_process_group(monkeypatch, module):
    killpg = Mock()
    monkeypatch.setattr(module, 'os', SimpleNamespace(name='posix', killpg=killpg))
    # Simulate POSIX constants as well as os.name when this test runs on Windows.
    monkeypatch.setattr(module, 'signal', SimpleNamespace(SIGKILL=9, SIGTERM=15))
    proc = Mock(pid=12345)
    module._terminate_group(proc, None)
    killpg.assert_called_once_with(12345, module.signal.SIGKILL)


@pytest.mark.asyncio
async def test_local_server_timeout_escalation_on_windows(monkeypatch):
    monkeypatch.setattr(localengine, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(localengine, 'signal', SimpleNamespace(SIGTERM=15))
    proc = Mock(pid=12345)
    proc.poll.return_value = None
    proc.wait.side_effect = [localengine.subprocess.TimeoutExpired('fixture', 1), 0]
    await localengine._kill(proc)
    proc.terminate.assert_called_once_with()
    proc.kill.assert_called_once_with()
