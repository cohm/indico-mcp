"""The .env file is read from the working directory, as the docs say.

server.py loads .env at import time, so each test imports it in a fresh
interpreter started in a temporary directory holding a .env file. The code runs
from a script file kept elsewhere, as the indico-mcp console script does:
python-dotenv treats ``python -c`` as interactive and searches the working
directory then, whatever server.py asks for.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest


def _run_in(
    directory: Path, code: str, script_dir: Path
) -> subprocess.CompletedProcess[str]:
    script = script_dir / "run.py"
    script.write_text(code)
    # os.environ has no INDICO_* here (conftest's clean_indico_env), so only
    # the .env file can supply them.
    return subprocess.run(
        [sys.executable, str(script)],
        cwd=directory,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.fixture
def dotenv_dir(tmp_path):
    directory = tmp_path / "workdir"
    directory.mkdir()
    (directory / ".env").write_text(
        "INDICO_BASE_URL=https://indico.example.org\nINDICO_TOKEN=indp_from_dotenv\n"
    )
    return directory


@pytest.fixture
def script_dir(tmp_path):
    directory = tmp_path / "scripts"
    directory.mkdir()
    return directory


def test_dotenv_in_working_directory_is_loaded(dotenv_dir, script_dir):
    result = _run_in(
        dotenv_dir,
        "import os, indico_mcp.server; print(os.environ.get('INDICO_BASE_URL'))",
        script_dir,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "https://indico.example.org"


def test_http_mode_refuses_a_token_from_dotenv(dotenv_dir, script_dir):
    result = _run_in(
        dotenv_dir,
        "import sys; sys.argv = ['indico-mcp', '--transport', 'http']; "
        "from indico_mcp.server import main; main()",
        script_dir,
    )
    assert result.returncode == 2
    assert "unset INDICO_TOKEN" in result.stderr


def test_dotenv_in_a_parent_directory_is_not_loaded(tmp_path, script_dir):
    # An ancestor's .env (e.g. ~/.env) must not decide INDICO_BASE_URL, which
    # is where callers' tokens are sent for the token check in HTTP mode.
    (tmp_path / ".env").write_text("INDICO_BASE_URL=https://parent.example.org\n")
    child = tmp_path / "child"
    child.mkdir()
    result = _run_in(
        child,
        "import os, indico_mcp.server; print(os.environ.get('INDICO_BASE_URL'))",
        script_dir,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "None"


def test_environment_variable_wins_over_dotenv(dotenv_dir, script_dir, monkeypatch):
    monkeypatch.setenv("INDICO_BASE_URL", "https://indico.from-env.org")
    result = _run_in(
        dotenv_dir,
        "import os, indico_mcp.server; print(os.environ.get('INDICO_BASE_URL'))",
        script_dir,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "https://indico.from-env.org"
