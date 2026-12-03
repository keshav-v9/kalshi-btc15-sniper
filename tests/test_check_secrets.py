"""The pre-commit guard blocks secrets and personal info. Fake values are built at runtime
so this file itself never trips the guard."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CHECK = ROOT / "scripts" / "check_secrets.py"

FAKE = {
    "discord token": "M" + "A" * 25 + "." + "abcdef" + "." + "x" * 30,
    "private key": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "webhook": "https://discord.com/api/" + "webhooks/123456/abcDEF",
    "key id": "KALSHI_KEY_ID" + "=" + "abc123",
    "uuid": "-".join(["9c4e28ba", "2fa1", "11d2", "883f", "0016d3cca427"]),
    "email": "someone" + "@" + "gmail.com",
    "home path": "/" + "Users/alice/kalshi",
}


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(tmp_path), "config", k, v], check=True)
    return tmp_path


def _check(repo, *files):
    for name, text in files:
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        subprocess.run(["git", "-C", str(repo), "add", "-f", name], check=True)
    r = subprocess.run([sys.executable, str(CHECK)], cwd=repo, capture_output=True, text=True)
    return r.returncode, r.stderr


def test_clean_change_passes(repo):
    code, err = _check(repo, ("bot.py", 'key_id = os.environ.get("KALSHI_KEY_ID")\n'),
                       (".env.example", "".join(k + "=" + chr(10) for k in ("KALSHI_KEY_ID", "DISCORD_BOT_TOKEN"))))
    assert code == 0, err


@pytest.mark.parametrize("kind", sorted(FAKE))
def test_each_secret_kind_is_blocked_without_echoing_it(repo, kind):
    code, err = _check(repo, ("notes.md", f"hello\n{FAKE[kind]}\n"))
    assert code == 1 and "notes.md:2" in err
    assert FAKE[kind] not in err  # never print the secret


@pytest.mark.parametrize("name", [".env", "config/.env.prod", "bot.key", "kalshi.pem",
                                  "data/paper/ledger.sqlite", "ledger.sqlite-wal", ".vscode/settings.json", "KILL"])
def test_secret_files_are_blocked_by_name(repo, name):
    code, err = _check(repo, (name, "x\n"))
    assert code == 1 and name in err


def test_hook_is_wired_up():
    hook = (ROOT / ".githooks" / "pre-commit").read_text()
    assert "scripts/check_secrets.py" in hook
    assert (ROOT / ".githooks" / "pre-commit").stat().st_mode & 0o111


def test_whole_repo_is_clean_right_now():
    if shutil.which("git") is None:
        pytest.skip("no git")
    r = subprocess.run([sys.executable, str(CHECK), "--all"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
