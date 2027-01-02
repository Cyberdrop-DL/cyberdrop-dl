from __future__ import annotations

import os
from pathlib import Path

import pytest

from cyberdrop_dl import xdg


def test_returns_absolute_environment_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_path = tmp_path / "custom"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(env_path))
    result = xdg._get_env("XDG_CONFIG_HOME", "~/.config")
    assert result == Path(env_path)


def test_returns_default_when_environment_variable_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    result = xdg._get_env("XDG_CONFIG_HOME", "~/test")
    assert result.name == "test"


def test_returns_default_when_environment_variable_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    result = xdg._get_env("XDG_CONFIG_HOME", "~/test")
    assert result.name == "test"


def test_returns_default_when_environment_variable_is_relative(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/path")
    result = xdg._get_env("XDG_CONFIG_HOME", "~/test")
    assert result.name == "test"


@pytest.mark.skipif(os.name == "nt", reason="Unix only")
def test_expands_home_in_environment_variable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "sub"))
    monkeypatch.setenv("XDG_CONFIG_HOME", "~/custom")
    result = xdg._get_env("XDG_CONFIG_HOME", "~/.config")
    assert result == Path(tmp_path / "sub/custom").resolve()


@pytest.mark.skipif(os.name == "nt", reason="Unix only")
def test_expands_home_in_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "sub"))
    result = xdg._get_env("XDG_CONFIG_HOME", "~/.config")
    assert result == (tmp_path / "sub/.config").resolve()


def test_environment_variable_takes_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_path = tmp_path / "env"
    default_path = tmp_path / "default"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(env_path))
    result = xdg._get_env("XDG_CONFIG_HOME", str(default_path))
    assert result == env_path
    assert result != default_path


def test_default_is_resolved_to_absolute_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    result = xdg._get_env("XDG_CONFIG_HOME", "./config")
    assert result.is_absolute()
    assert result == Path("./config").resolve()
