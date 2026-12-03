"""Shell scripts: syntax, and the manual-stop markers autostart.sh relies on."""

import subprocess
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def test_scripts_parse():
    for p in SCRIPTS.glob("*.sh"):
        subprocess.run(["bash", "-n", str(p)], check=True)


def test_manual_stop_markers_match_autostart():
    auto = (SCRIPTS / "autostart.sh").read_text()
    for name in ("live", "paper", "recorders"):
        s = (SCRIPTS / f"{name}.sh").read_text()
        start, stop = s.index("  start)"), s.index("  stop)")
        assert f"rm -f data/.stopped-{name}" in s[start:stop]  # start clears it
        assert f"touch data/.stopped-{name}" in s[stop:]  # stop sets it
        assert f"[ -f data/.stopped-{name} ] || scripts/{name}.sh start" in auto


def test_autostart_keeps_bots_alive_across_its_own_restarts():
    auto = (SCRIPTS / "autostart.sh").read_text()
    assert "<key>AbandonProcessGroup</key><true/>" in auto  # supervisor restart must not kill the bots
    assert "<key>KeepAlive</key><true/>" in auto and "<key>RunAtLoad</key><true/>" in auto
