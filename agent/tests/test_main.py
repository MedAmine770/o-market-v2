"""The command line, without a server or Docker."""

from __future__ import annotations

import stat

import pytest
from orch_worker.agent import EXIT_CONFIG

from omarket_agent import __main__ as agent


def test_save_token_asks_and_stores_it_for_the_owner_only(tmp_path, monkeypatch, caplog, capsys):
    path = tmp_path / "token"
    for token in ("omh_first", "omh_second"):  # the second replaces the first
        monkeypatch.setattr(agent.getpass, "getpass", lambda prompt, token=token: f" {token}\n")
        assert agent.main(["--save-token", str(path)]) == 0
        assert path.read_text() == token
        assert stat.S_IMODE(path.stat().st_mode) == 0o400
    shown = capsys.readouterr()
    assert "omh_" not in caplog.text + shown.out + shown.err


@pytest.mark.parametrize("pasted", ["", "docker run --rm"])
def test_save_token_refuses_what_is_not_a_token(tmp_path, monkeypatch, pasted):
    path = tmp_path / "token"
    monkeypatch.setattr(agent.getpass, "getpass", lambda prompt: pasted)
    assert agent.main(["--save-token", str(path)]) == EXIT_CONFIG
    assert not path.exists()


def test_the_server_is_required():
    with pytest.raises(SystemExit):
        agent.main(["--token-file", "/nonexistent"])
