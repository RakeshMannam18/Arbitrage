import pytest
from dotenv import dotenv_values

from arbitrage.envfile import update_env


def test_updates_only_given_keys_and_keeps_comments(tmp_path):
    p = tmp_path / ".env"
    p.write_text("# my comment\nBINANCE_API_KEY=old\nOTHER=keep\n", encoding="utf-8")
    update_env(p, {"BINANCE_API_KEY": "new", "BINANCE_API_SECRET": "s3cret"})
    text = p.read_text(encoding="utf-8")
    assert "# my comment" in text
    assert dotenv_values(p) == {"BINANCE_API_KEY": "new", "OTHER": "keep", "BINANCE_API_SECRET": "s3cret"}


def test_none_removes_key(tmp_path):
    p = tmp_path / ".env"
    p.write_text("A=1\nB=2\n", encoding="utf-8")
    update_env(p, {"A": None})
    assert dotenv_values(p) == {"B": "2"}


def test_creates_file(tmp_path):
    p = tmp_path / ".env"
    update_env(p, {"X": "1"})
    assert dotenv_values(p) == {"X": "1"}


def test_special_characters_round_trip(tmp_path):
    p = tmp_path / ".env"
    value = 'pa ss#wo"rd=\\x'
    update_env(p, {"BITGET_API_PASSPHRASE": value})
    assert dotenv_values(p)["BITGET_API_PASSPHRASE"] == value


def test_rejects_line_breaks_to_prevent_injection(tmp_path):
    p = tmp_path / ".env"
    with pytest.raises(ValueError):
        update_env(p, {"BINANCE_API_KEY": "abc\nTRADING_DISABLED=false"})
    assert not p.exists()


def test_duplicate_keys_collapse_to_one(tmp_path):
    p = tmp_path / ".env"
    p.write_text("K=1\nK=2\n", encoding="utf-8")
    update_env(p, {"K": "3"})
    assert p.read_text(encoding="utf-8").count("K=") == 1
    assert dotenv_values(p) == {"K": "3"}
