import mcpbrain.cli as cli


def test_dispatch_records_cadences(monkeypatch):
    import mcpbrain.cli as cli
    seen = {}
    def _fake(argv):
        seen["argv"] = argv
        return 0
    monkeypatch.setattr("mcpbrain.records_cadences.main", _fake)
    cli.main(["records-prune", "--days", "7"])
    assert seen["argv"][0] == "records-prune" and "--days" in seen["argv"]
    cli.main(["records-health"])
    assert seen["argv"][0] == "records-health"


def test_dispatch_routes_each_subcommand(monkeypatch):
    called = {}
    monkeypatch.setattr(cli, "_daemon_main", lambda a: called.setdefault("daemon", a))
    monkeypatch.setattr(cli, "_auth_main",   lambda a: called.setdefault("auth", a))
    monkeypatch.setattr(cli, "_mcp_main",    lambda: called.setdefault("mcp", True))
    monkeypatch.setattr(cli, "_setup_main",  lambda a: called.setdefault("setup", a))
    monkeypatch.setattr(cli, "_update_main", lambda a: called.setdefault("update", a))
    monkeypatch.setattr(cli, "_tray_main",   lambda a: called.setdefault("tray", a))
    cli.main(["daemon", "--once"]);     assert "daemon" in called
    assert called["daemon"] == ["--once"]
    cli.main(["mcp-server"]);           assert called["mcp"] is True
    cli.main(["auth", "--client-secrets", "x"]); assert "auth" in called
    assert called["auth"] == ["--client-secrets", "x"]
    cli.main(["setup"]);  cli.main(["update"]);  cli.main(["tray"])
    assert {"setup","update","tray"} <= set(called)


def test_gardener_meeting_subcommands_removed():
    import pytest
    for c in ("records-gardener", "meeting-packs"):
        with pytest.raises(SystemExit):
            cli.main([c])


def test_home_subcommand(capsys):
    import mcpbrain.cli as _cli
    import mcpbrain.config as _cfg
    import unittest.mock as mock
    with mock.patch.object(_cfg, "app_dir", return_value="/fake/home"):
        _cli.main(["home"])
    assert "/fake/home" in capsys.readouterr().out


def test_dispatch_records_digest(monkeypatch):
    seen = {}
    monkeypatch.setattr("mcpbrain.records_cadences.main",
                        lambda argv: seen.setdefault("argv", argv))
    cli.main(["records-digest", "--days", "7"])
    assert seen["argv"][:3] == ["records-digest", "--days", "7"]


def test_auto_change_mode_prints_the_configured_mode(tmp_path, monkeypatch, capsys):
    import json
    monkeypatch.setattr("mcpbrain.config.app_dir", lambda: tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"auto_changes": {"reference": "ask"}}))
    cli.main(["auto-change-mode", "reference"])
    assert capsys.readouterr().out.strip() == "ask"


def test_no_routine_imports_mcpbrain_through_system_python():
    """Routines run in a scheduled session's shell, where `python3` is the
    system interpreter: mcpbrain lives in uv's tool venv, so `python3 -c "from
    mcpbrain import ..."` fails on every install (the reference-gardener fell
    back to "off" every week). Routines go through the `mcpbrain` CLI."""
    from pathlib import Path
    import mcpbrain
    for f in (Path(mcpbrain.__file__).parent / "routines").glob("*.md"):
        text = f.read_text()
        assert "from mcpbrain" not in text and "import mcpbrain" not in text, f.name
