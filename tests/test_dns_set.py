"""Тесты root-helper'а templates/routeweave-dns-set.sh без root и сети.

Helper запускается как обычный пользователь против временного каталога
ROUTEWEAVE_ETC, рендерер — реальный templates/render_mihomo.py, а
systemctl подменяется скриптом, который пишет вызовы в лог.
"""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parents[1]
HELPER = REPO / "templates" / "routeweave-dns-set.sh"
RENDER = REPO / "templates" / "render_mihomo.py"

BASE_ENV = {
    "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
}


def fake_systemctl(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / "systemctl"
    path.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$SYSTEMCTL_LOG"\n'
        "count=0\n"
        'if [ -f "$SYSTEMCTL_COUNT" ]; then count=$(cat "$SYSTEMCTL_COUNT"); fi\n'
        "count=$((count + 1))\n"
        'printf "%s" "$count" > "$SYSTEMCTL_COUNT"\n'
        'if [ "${FAKE_SYSTEMCTL_FAIL_FIRST:-0}" = "1" ] && [ "$count" -eq 1 ]; then\n'
        '  echo "Job for mihomo.service failed" >&2\n'
        "  exit 1\n"
        "fi\n"
        'exit "${FAKE_SYSTEMCTL_RC:-0}"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def make_etc(tmp_path, env_text, config_text="# old config\n", env_mode=0o640, config_mode=0o600):
    etc = tmp_path / "etc"
    etc.mkdir()
    env_file = etc / ".env"
    env_file.write_text(env_text, encoding="utf-8")
    env_file.chmod(env_mode)
    config = etc / "config.yaml"
    config.write_text(config_text, encoding="utf-8")
    config.chmod(config_mode)
    return etc, env_file, config


def run_dns_set(tmp_path, etc, *args, extra_env=None):
    env = dict(BASE_ENV)
    env.update(
        {
            "HOME": str(tmp_path),
            "ROUTEWEAVE_ETC": str(etc),
            "ROUTEWEAVE_RENDER": str(RENDER),
            "ROUTEWEAVE_PYTHON": sys.executable,
            "SYSTEMCTL": str(fake_systemctl(tmp_path)),
            "SYSTEMCTL_LOG": str(tmp_path / "systemctl.log"),
            "SYSTEMCTL_COUNT": str(tmp_path / "systemctl.count"),
        }
    )
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(HELPER), *args],
        check=False,
        text=True,
        capture_output=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )


def systemctl_calls(tmp_path):
    log = tmp_path / "systemctl.log"
    if not log.exists():
        return []
    return [line for line in log.read_text(encoding="utf-8").splitlines() if line]


def helper_temp_files(etc):
    return sorted(p.name for p in etc.iterdir() if p.name not in (".env", "config.yaml"))


def test_dns_set_upserts_primary_and_secondary(tmp_path):
    env_text = (
        "# комментарий владельца\n"
        "PANEL_USER=admin\n"
        "DNS_PRIMARY='77.88.8.8'\n"
        "KEEP='value with spaces'\n"
        "DNS_PRIMARY='1.1.1.1'\n"
        "DNS_SECONDARY='8.8.8.8'\n"
        "DNS_SECONDARY='8.8.4.4'\n"
        "MIHOMO_SECRET='s3cret'\n"
    )
    etc, env_file, config = make_etc(tmp_path, env_text)

    proc = run_dns_set(
        tmp_path, etc, "--primary", "1.1.1.1", "--secondary", "1.0.0.1"
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""
    assert proc.stderr == ""

    lines = env_file.read_text(encoding="utf-8").splitlines()
    assert "# комментарий владельца" in lines
    assert "PANEL_USER=admin" in lines
    assert "KEEP='value with spaces'" in lines
    assert "MIHOMO_SECRET='s3cret'" in lines
    assert lines.count("DNS_PRIMARY='1.1.1.1'") == 1
    assert lines.count("DNS_SECONDARY='1.0.0.1'") == 1
    assert all("77.88.8.8" not in line for line in lines)
    assert all("8.8.8.8" not in line and "8.8.4.4" not in line for line in lines)
    # Первое вхождение ключа заменено на месте, дубликаты удалены.
    assert lines[2] == "DNS_PRIMARY='1.1.1.1'"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o640

    cfg = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert cfg["dns"]["nameserver"] == ["1.1.1.1", "1.0.0.1"]
    assert cfg["dns"]["default-nameserver"] == ["1.1.1.1"]
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert systemctl_calls(tmp_path) == ["restart mihomo"]
    assert helper_temp_files(etc) == []


@pytest.mark.parametrize(
    "secondary_args",
    [("--secondary", ""), ()],
)
def test_dns_set_empty_secondary(tmp_path, secondary_args):
    etc, env_file, config = make_etc(
        tmp_path, "PANEL_USER=admin\nMIHOMO_SECRET=s3cret\n", config_text=""
    )

    proc = run_dns_set(tmp_path, etc, "--primary", "1.1.1.1", *secondary_args)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""
    assert proc.stderr == ""
    text = env_file.read_text(encoding="utf-8")
    assert "DNS_PRIMARY='1.1.1.1'\n" in text
    assert "DNS_SECONDARY=''\n" in text
    cfg = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert cfg["dns"]["nameserver"] == ["1.1.1.1"]
    assert cfg["dns"]["default-nameserver"] == ["1.1.1.1"]
    assert systemctl_calls(tmp_path) == ["restart mihomo"]
    assert helper_temp_files(etc) == []


@pytest.mark.parametrize(
    "args",
    [
        ("--primary", ""),
        ("--primary", "999.1.1.1"),
        ("--primary", "256.0.0.1"),
        ("--primary", "1.2.3"),
        ("--primary", "01.2.3.4"),
        ("--primary", "1.02.3.4"),
        ("--primary", "::1"),
        ("--primary", "2001:db8::1"),
        ("--primary", "dns.example.com"),
        ("--primary", "9.9.9.9;id"),
        ("--primary", "9.9.9.9 && id"),
        ("--primary", "9.9.9.9$(id)"),
        ("--primary", "`id`"),
        ("--primary", "1.1.1.1 --secondary 1.0.0.1"),
        ("--primary", "1.1.1.1", "--secondary", "bad"),
        ("--primary", "1.1.1.1", "--secondary", "::1"),
        ("--primary", "1.1.1.1", "--secondary", "256.1.1.1"),
        ("--primary", "1.1.1.1", "--secondary", "1.1.1.01"),
        ("--primary", "1.1.1.1", "extra"),
        ("--primary", "1.1.1.1", "--primary", "1.0.0.1"),
        ("--primary", "1.1.1.1", "--secondary", "1.0.0.1", "--secondary", "1.0.0.2"),
        ("--primary", "1.1.1.1", "--unknown", "x"),
        ("--primary",),
        ("--secondary", "1.1.1.1"),
        ("--primary", "1.1.1.1", "--secondary"),
        (),
    ],
)
def test_dns_set_rejects_invalid_arguments(tmp_path, args):
    env_text = "PANEL_USER=admin\nDNS_PRIMARY='9.9.9.9'\n"
    config_text = "# old config\n"
    etc, env_file, config = make_etc(tmp_path, env_text, config_text)

    proc = run_dns_set(tmp_path, etc, *args)

    assert proc.returncode == 1, (args, proc.stdout, proc.stderr)
    assert proc.stderr.startswith("routeweave-dns-set:"), proc.stderr
    assert env_file.read_text(encoding="utf-8") == env_text
    assert config.read_text(encoding="utf-8") == config_text
    assert systemctl_calls(tmp_path) == []
    assert helper_temp_files(etc) == []


def test_dns_set_render_error_leaves_files_untouched(tmp_path):
    env_text = (
        "PANEL_USER=admin\n"
        "MIHOMO_TUN_MTU='1'\n"
        "DNS_PRIMARY='9.9.9.9'\n"
    )
    config_text = "# old config\n"
    etc, env_file, config = make_etc(tmp_path, env_text, config_text)

    proc = run_dns_set(tmp_path, etc, "--primary", "1.1.1.1")

    assert proc.returncode == 1
    assert proc.stderr.startswith("routeweave-dns-set:")
    assert "MIHOMO_TUN_MTU" in proc.stderr
    assert env_file.read_text(encoding="utf-8") == env_text
    assert config.read_text(encoding="utf-8") == config_text
    assert systemctl_calls(tmp_path) == []
    assert helper_temp_files(etc) == []


def test_dns_set_restart_failure_rolls_back_both_files(tmp_path):
    env_text = "# original\nPANEL_USER=admin\nMIHOMO_SECRET=s3cret\n"
    config_text = "# original config\nold: true\n"
    etc, env_file, config = make_etc(
        tmp_path, env_text, config_text, env_mode=0o640, config_mode=0o640
    )

    proc = run_dns_set(
        tmp_path,
        etc,
        "--primary",
        "1.1.1.1",
        "--secondary",
        "1.0.0.1",
        extra_env={"FAKE_SYSTEMCTL_FAIL_FIRST": "1"},
    )

    assert proc.returncode == 1
    assert proc.stderr.startswith("routeweave-dns-set:")
    assert "откач" in proc.stderr.lower()
    assert env_file.read_text(encoding="utf-8") == env_text
    assert config.read_text(encoding="utf-8") == config_text
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o640
    assert stat.S_IMODE(config.stat().st_mode) == 0o640
    # Первый рестарт упал, после отката выполнена повторная попытка.
    assert systemctl_calls(tmp_path) == ["restart mihomo", "restart mihomo"]
    assert helper_temp_files(etc) == []


def test_dns_set_restart_failure_reports_failed_rollback_restart(tmp_path):
    env_text = "# original\nPANEL_USER=admin\n"
    config_text = "# original config\n"
    etc, env_file, config = make_etc(tmp_path, env_text, config_text)

    proc = run_dns_set(
        tmp_path, etc, "--primary", "1.1.1.1", extra_env={"FAKE_SYSTEMCTL_RC": "1"}
    )

    assert proc.returncode == 1
    assert proc.stderr.startswith("routeweave-dns-set:")
    assert "откач" in proc.stderr.lower()
    assert "повторный restart" in proc.stderr
    assert env_file.read_text(encoding="utf-8") == env_text
    assert config.read_text(encoding="utf-8") == config_text
    assert systemctl_calls(tmp_path) == ["restart mihomo", "restart mihomo"]
    assert helper_temp_files(etc) == []


@pytest.mark.parametrize("link_name", [".env", "config.yaml"])
def test_dns_set_rejects_symlink(tmp_path, link_name):
    etc = tmp_path / "etc"
    etc.mkdir()
    real_env = tmp_path / "real.env"
    real_env.write_text("PANEL_USER=admin\n", encoding="utf-8")
    real_config = tmp_path / "real.yaml"
    real_config.write_text("# real config\n", encoding="utf-8")
    env_file = etc / ".env"
    config = etc / "config.yaml"
    if link_name == ".env":
        env_file.symlink_to(real_env)
    else:
        env_file.write_text("PANEL_USER=admin\n", encoding="utf-8")
    if link_name == "config.yaml":
        config.symlink_to(real_config)
    else:
        config.write_text("# config\n", encoding="utf-8")

    proc = run_dns_set(tmp_path, etc, "--primary", "1.1.1.1")

    assert proc.returncode == 1
    assert proc.stderr.startswith("routeweave-dns-set:")
    assert "симлинк" in proc.stderr
    assert real_env.read_text(encoding="utf-8") == "PANEL_USER=admin\n"
    assert real_config.read_text(encoding="utf-8") == "# real config\n"
    assert systemctl_calls(tmp_path) == []
    assert helper_temp_files(etc) == []


@pytest.mark.parametrize("missing", [".env", "config.yaml"])
def test_dns_set_requires_existing_files(tmp_path, missing):
    env_text = "PANEL_USER=admin\n"
    config_text = "# config\n"
    etc, env_file, config = make_etc(tmp_path, env_text, config_text)
    (etc / missing).unlink()

    proc = run_dns_set(tmp_path, etc, "--primary", "1.1.1.1")

    assert proc.returncode == 1
    assert proc.stderr.startswith("routeweave-dns-set:")
    assert "не найден" in proc.stderr
    remaining = config if missing == ".env" else env_file
    assert remaining.exists()
    assert systemctl_calls(tmp_path) == []
    assert helper_temp_files(etc) == []
