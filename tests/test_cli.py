import json
import shutil

import pytest

from shopify_audit.cli import main

from .conftest import DEMO, ROOT


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    shutil.copytree(ROOT / "config", tmp_path / "config")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_dry_run_with_fixtures_writes_report(workdir, capsys):
    assert main(["audit", "--fixtures", str(DEMO)]) == 0
    out = capsys.readouterr().out
    assert "audited 9, would activate 2, blocked 3, flagged 4" in out
    reports = list((workdir / "reports" / "example-store").glob("*.json"))
    assert len(reports) == 1 and json.loads(reports[0].read_text())["mode"] == "dry_run"


def test_real_run_without_token_explains_and_never_connects(workdir, capsys, monkeypatch):
    monkeypatch.delenv("SHOPIFY_TOKEN_EXAMPLE_STORE", raising=False)
    assert main(["audit"]) == 1
    assert "SHOPIFY_TOKEN_EXAMPLE_STORE is not set" in capsys.readouterr().err


def test_apply_requires_exactly_one_store(workdir, capsys):
    assert main(["audit", "--apply", "--fixtures", str(DEMO)]) == 2
    assert "exactly one --store" in capsys.readouterr().err


def test_apply_requires_a_dry_run_report(workdir, capsys):
    assert main(["audit", "--apply", "--store", "example-store", "--fixtures", str(DEMO)]) == 2
    assert "No dry-run report" in capsys.readouterr().err


def test_apply_needs_typed_approval(workdir, capsys, monkeypatch):
    main(["audit", "--fixtures", str(DEMO)])
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    assert main(["audit", "--apply", "--store", "example-store", "--fixtures", str(DEMO)]) == 1
    assert "Nothing was changed" in capsys.readouterr().out
    assert not list((workdir / "reports" / "example-store").glob("*-apply.json"))


def test_apply_with_approval_writes_apply_report(workdir, capsys, monkeypatch):
    main(["audit", "--fixtures", str(DEMO)])
    monkeypatch.setattr("builtins.input", lambda prompt: "example-store")
    assert main(["audit", "--apply", "--store", "example-store", "--fixtures", str(DEMO)]) == 0
    assert "activated 2 of 2" in capsys.readouterr().out
    apply_json = next((workdir / "reports" / "example-store").glob("*-apply.json"))
    assert json.loads(apply_json.read_text())["mode"] == "apply"


def test_token_never_printed(workdir, capsys, monkeypatch):
    secret = "shp" + "at_" + "feedface" * 4  # fake token
    monkeypatch.setenv("SHOPIFY_TOKEN_EXAMPLE_STORE", secret)
    main(["audit"])  # network is disabled, so this fails, and the error must be masked
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err


def test_check_text(workdir, capsys):
    assert main(["check-text", "Super s0ft og k0mfortabel"]) == 1
    out = capsys.readouterr().out
    assert "soft" in out and "komfortabel" in out


def test_image_metrics(workdir, capsys):
    main(["image-metrics", str(DEMO / "images" / "blurry_pants_1.jpg")])
    assert "very_low" in capsys.readouterr().out
