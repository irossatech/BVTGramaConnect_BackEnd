"""The qa server's shell scripts (deploy/qa/): syntax, and where qa's runserver listens (BE-SEC-205, BVTGC-190).

QA_BIND picks the address: 0.0.0.0 (the default, also the server's own address over plain HTTP) or
127.0.0.1 (only the panel's nginx, so qa is reached through its HTTPS domain). It is remembered in
~/.bvt-grama/bind like the port, so the keep-alive and later deploys keep it. The bind lines of
BVT-start.sh are run here in bash, the way the script runs them; the tests skip without bash.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

QA = Path(__file__).resolve().parents[2] / "deploy" / "qa"
START = QA / "BVT-start.sh"


def _bash() -> str | None:
    found = shutil.which("bash")
    if found and "system32" not in found.lower():  # WSL's launcher on Windows is not a usable bash here
        return found
    for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
        if Path(candidate).exists():
            return candidate
    return None


BASH = _bash()
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")


@needs_bash
@pytest.mark.parametrize("script", sorted(p.name for p in QA.glob("*.sh")))
def test_every_qa_script_parses(script):
    result = subprocess.run([BASH, "-n", str(QA / script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def _bind_lines() -> str:
    """The lines of BVT-start.sh that choose and check the address."""
    lines = START.read_text(encoding="utf-8").splitlines()
    first = next(i for i, line in enumerate(lines) if line.startswith('BIND="${QA_BIND'))
    return "\n".join(lines[first:first + 3])


def _choose(tmp_path, qa_bind: str | None = None, remembered: str | None = None):
    """Run the bind lines with a fresh state folder; return (exit code, chosen address or error)."""
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    if remembered is not None:
        (state / "bind").write_text(remembered + "\n", encoding="utf-8")
    script = 'fail() { echo "$*" >&2; exit 1; }\nset -euo pipefail\n' + _bind_lines() + '\necho "$BIND"\n'
    env = {k: v for k, v in os.environ.items() if k != "QA_BIND"}
    env["STATE_DIR"] = state.as_posix()
    if qa_bind is not None:
        env["QA_BIND"] = qa_bind
    result = subprocess.run([BASH, "-c", script], capture_output=True, text=True, env=env)
    return result.returncode, (result.stdout.strip() or result.stderr.strip())


@needs_bash
def test_qa_listens_on_every_address_by_default(tmp_path):
    assert _choose(tmp_path) == (0, "0.0.0.0")


@needs_bash
def test_qa_bind_127_is_taken_and_then_remembered(tmp_path):
    assert _choose(tmp_path, qa_bind="127.0.0.1") == (0, "127.0.0.1")
    assert _choose(tmp_path, remembered="127.0.0.1") == (0, "127.0.0.1")  # the keep-alive passes no QA_BIND
    assert _choose(tmp_path, qa_bind="0.0.0.0", remembered="127.0.0.1") == (0, "0.0.0.0")  # opened again


@needs_bash
@pytest.mark.parametrize("value", ["192.168.1.5", "localhost", "0.0.0.0:9501", ""])
def test_any_other_address_stops_the_start(tmp_path, value):
    code, message = _choose(tmp_path, qa_bind=value)
    if value == "":
        assert (code, message) == (0, "0.0.0.0")  # an empty QA_BIND means "not set": the remembered one or the default
    else:
        assert code == 1 and "QA_BIND must be 0.0.0.0" in message


def test_runserver_uses_the_chosen_address_and_remembers_it():
    text = START.read_text(encoding="utf-8")
    assert re.search(r'manage\.py runserver "\$BIND:\$PORT"', text)
    assert 'runserver "0.0.0.0:' not in text
    assert 'echo "$BIND" >"$STATE_DIR/bind"' in text
    # Production keeps Gunicorn on 127.0.0.1 whatever QA_BIND says.
    assert '--bind "127.0.0.1:$PORT"' in text
