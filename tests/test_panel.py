"""Тесты панели Routeweave: авторизация, CSRF, заголовки, списки, фоновое применение.

Тесты не требуют root и сети: внешние команды всегда подменяются стабом
``run_cmd``, а API mihomo — заглушкой. Конфигурация готовится в tmp_path,
модуль ``panel/app.py`` загружается заново с ``ROUTEWEAVE_ETC`` из окружения.
"""

import base64
import importlib.util
import json
import logging
import os
import subprocess
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

# Тестовый клиент Starlette ещё использует httpx и предупреждает об этом.
# Гасим предупреждение до импорта, чтобы строгий filterwarnings в pytest.ini
# (его ведёт другой исполнитель) не превратил его в ошибку.
warnings.filterwarnings(
    "ignore",
    message=r"Using `httpx` with `starlette\.testclient` is deprecated",
)

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
APP_PATH = ROOT / "panel" / "app.py"
AUTH = ("admin", "secret")
MUTATING = ("POST", "PUT", "DELETE", "PATCH")

ENV_CONTENT = """\
PANEL_USER=admin
PANEL_PASS=secret
MIHOMO_SECRET=x
SERVER_IP=192.168.1.10
BASE_DOMAIN=
SOCKS_URL=
WG_SUBNET=10.66.66.0/24
TG_LINK_IP=
"""

# Компактный ответ helper'а Tailscale: CGNAT-адрес — заглушка из 100.64.0.0/10.
TAILSCALE_FIELDS = {
    "installed": True,
    "daemon": "active",
    "backend": "Running",
    "self_ip": "100.64.0.10",
    "advertised": True,
    "approved": True,
    "peers": 1,
    "iface": "tailscale0",
    "rx_bytes": 1000,
    "tx_bytes": 2000,
    "error": "",
}
TAILSCALE_JSON = json.dumps(TAILSCALE_FIELDS, separators=(",", ":"))


def default_handler(args, timeout=60):
    """Стаб внешних команд: сервисы активны, helper'ы отвечают успехом."""
    joined = " ".join(args)
    if "is-active" in args:
        return subprocess.CompletedProcess(args, 0, "active\n", "")
    if joined.endswith("routeweave-tgws-state.sh"):
        return subprocess.CompletedProcess(args, 0, "running\n", "")
    if joined.endswith("routeweave-tailscale-state.sh"):
        return subprocess.CompletedProcess(args, 0, TAILSCALE_JSON + "\n", "")
    if joined.endswith("routeweave-update-lists.sh"):
        return subprocess.CompletedProcess(args, 0, "списки обновлены\n", "")
    return subprocess.CompletedProcess(args, 0, "", "")


FIXED_RATE_LIMIT_ENV = {
    "PANEL_RATE_LIMIT": "100000",
    "PANEL_AUTH_RATE_LIMIT": "100000",
}


class PanelClient(TestClient):
    """TestClient, который по умолчанию шлёт X-Requested-With для мутаций.

    Так обычные тесты не обязаны помнить про CSRF-заголовок, а тесты самой
    CSRF-проверки выключают автоинъекцию (``inject_csrf = False``).
    """

    inject_csrf = True

    def request(self, method, url, **kwargs):
        if self.inject_csrf and method.upper() in MUTATING:
            headers = dict(kwargs.get("headers") or {})
            headers.setdefault("X-Requested-With", "Routeweave")
            kwargs["headers"] = headers
        return super().request(method, url, **kwargs)


@pytest.fixture
def etc(tmp_path, monkeypatch):
    """Каталог конфигурации с .env; ROUTEWEAVE_ETC виден при импорте модуля."""
    etc_dir = tmp_path / "etc"
    (etc_dir / "lists").mkdir(parents=True)
    (etc_dir / ".env").write_text(ENV_CONTENT, encoding="utf-8")
    monkeypatch.setenv("ROUTEWEAVE_ETC", str(etc_dir))
    # Версия FreeTurn читается из временного файла, а не из /opt рабочей машины.
    monkeypatch.setenv(
        "ROUTEWEAVE_FREETURN_VERSION_FILE", str(etc_dir / "freeturn-version")
    )
    for name, value in FIXED_RATE_LIMIT_ENV.items():
        monkeypatch.setenv(name, value)
    return etc_dir


def make_client(monkeypatch, handler=default_handler):
    """Загружает panel/app.py как отдельный модуль и подменяет run_cmd."""
    # TestClient шлёт Host: testserver. Прод-код allowlist не ослабляем:
    # добавляем testserver только в тестовом окружении.
    hosts = [h.strip() for h in os.environ.get("PANEL_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if "testserver" not in hosts:
        hosts.append("testserver")
    monkeypatch.setenv("PANEL_ALLOWED_HOSTS", ",".join(hosts))

    spec = importlib.util.spec_from_file_location("rw_panel_app", APP_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    calls = []

    def fake_run_cmd(args, timeout=60):
        calls.append(list(args))
        return handler(list(args), timeout)

    monkeypatch.setattr(module, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(module, "mihomo_api", lambda path, method="GET": (200, "test"))
    return module, PanelClient(module.app), calls


@pytest.fixture
def panel(etc, monkeypatch):
    module, client, calls = make_client(monkeypatch)
    return SimpleNamespace(module=module, client=client, calls=calls, etc=etc)


# ---------------- Авторизация ----------------

def test_auth_required_and_security_headers(panel):
    response = panel.client.get("/api/status")
    assert response.status_code == 401
    assert response.json()["detail"] == "Требуется авторизация"
    assert response.headers["www-authenticate"].startswith("Basic")
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert "default-src 'self'" in response.headers["content-security-policy"]


def test_auth_ok_and_wrong_password(panel):
    ok = panel.client.get("/api/status", auth=AUTH)
    assert ok.status_code == 200
    wrong = panel.client.get("/api/status", auth=("admin", "wrong"))
    assert wrong.status_code == 401


def test_non_ascii_password_is_401_not_500(panel):
    token = base64.b64encode("admin:пароль".encode()).decode("ascii")
    response = panel.client.get("/api/status", headers={"Authorization": "Basic " + token})
    assert response.status_code == 401


def test_empty_credentials_are_401(panel):
    response = panel.client.get("/api/status", auth=("", ""))
    assert response.status_code == 401


def test_empty_panel_pass_fails_fast(etc, monkeypatch):
    (etc / ".env").write_text("PANEL_USER=admin\nPANEL_PASS=\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        make_client(monkeypatch)


# ---------------- Разбор .env (кавычки и экранирование) ----------------

def write_env(etc, content):
    """Перезаписывает .env; модуль загружается заново уже с новым файлом."""
    (etc / ".env").write_text(content, encoding="utf-8")


def test_env_double_quoted_password_with_space(etc, monkeypatch):
    write_env(etc, 'PANEL_USER=admin\nPANEL_PASS="p@ss word"\n')
    module, client, _ = make_client(monkeypatch)
    assert module.load_env()["PANEL_PASS"] == "p@ss word"
    assert client.get("/api/status", auth=("admin", "p@ss word")).status_code == 200
    # литеральные кавычки в пароле — уже другое значение
    assert client.get("/api/status", auth=("admin", '"p@ss word"')).status_code == 401


def test_env_quoted_value_keeps_edges_and_spaces(etc, monkeypatch):
    write_env(etc, 'PANEL_USER=admin\nPANEL_PASS=" secret "\n')
    module, client, _ = make_client(monkeypatch)
    assert module.env_value("PANEL_PASS") == " secret "
    assert client.get("/api/status", auth=("admin", " secret ")).status_code == 200
    assert client.get("/api/status", auth=("admin", "secret")).status_code == 401


def test_env_hash_inside_quotes_not_truncated(etc, monkeypatch):
    write_env(etc, 'PANEL_USER=admin\nPANEL_PASS=secret\nBASE_DOMAIN="a#b"\n')
    module, client, _ = make_client(monkeypatch)
    assert module.load_env()["BASE_DOMAIN"] == "a#b"
    config = client.get("/api/status", auth=AUTH).json()["config"]
    assert config["base_domain"] == "a#b"


def test_env_escaped_quote_semantics(etc, monkeypatch):
    # В файле ровно: PANEL_PASS="a\\\"b" — символы: a, \, \, \, ", b.
    # Однопроходный разбор: \\ -> \, затем \" -> " ⇒ значение a\"b.
    write_env(etc, 'PANEL_USER=admin\n' + r'PANEL_PASS="a\\\"b"' + "\n")
    module, client, _ = make_client(monkeypatch)
    assert module.load_env()["PANEL_PASS"] == r'a\"b'
    assert client.get("/api/status", auth=("admin", r'a\"b')).status_code == 200
    assert client.get("/api/status", auth=("admin", 'a"b')).status_code == 401


def test_env_unknown_escape_kept_as_is(etc, monkeypatch):
    write_env(etc, 'PANEL_USER=admin\nPANEL_PASS="a\\nb"\n')
    module, _, _ = make_client(monkeypatch)
    # \n не превращается в перевод строки — остаются два символа
    assert module.load_env()["PANEL_PASS"] == "a\\nb"


def test_env_single_quotes_no_escape(etc, monkeypatch):
    write_env(etc, "PANEL_USER=admin\n" + r"PANEL_PASS='a\\b'" + "\n")
    module, client, _ = make_client(monkeypatch)
    # shell-семантика одинарных кавычек: обратные слэши не раскрываются
    assert module.load_env()["PANEL_PASS"] == r"a\\b"
    assert client.get("/api/status", auth=("admin", r"a\\b")).status_code == 200


def test_env_installer_quote_escape(etc, monkeypatch):
    # install.sh пишет апостроф как '\'' — панель читает его обратно тем же.
    write_env(etc, "PANEL_USER=admin\n" + r"PANEL_PASS='a'\''b'" + "\n")
    module, client, _ = make_client(monkeypatch)
    assert module.load_env()["PANEL_PASS"] == "a'b"
    assert client.get("/api/status", auth=("admin", "a'b")).status_code == 200
    assert client.get("/api/status", auth=("admin", r"a'\''b")).status_code == 401


def test_env_multiple_escaped_apostrophes(etc, monkeypatch):
    write_env(etc, "PANEL_USER=admin\n" + r"PANEL_PASS='it'\''s'\''ok'" + "\n")
    module, client, _ = make_client(monkeypatch)
    assert module.load_env()["PANEL_PASS"] == "it's'ok"
    assert client.get("/api/status", auth=("admin", "it's'ok")).status_code == 200


def test_env_concatenated_quote_segments(etc, monkeypatch):
    # shell-семантика: соседние сегменты в разных кавычках склеиваются
    write_env(etc, "PANEL_USER=admin\nPANEL_PASS='a'" + '"b"' + "\n")
    module, _, _ = make_client(monkeypatch)
    assert module.load_env()["PANEL_PASS"] == "ab"


def test_env_hash_inside_single_quotes_not_truncated(etc, monkeypatch):
    write_env(etc, "PANEL_USER=admin\nPANEL_PASS=secret\n" + r"BASE_DOMAIN='a#b'" + "\n")
    module, client, _ = make_client(monkeypatch)
    assert module.load_env()["BASE_DOMAIN"] == "a#b"
    config = client.get("/api/status", auth=AUTH).json()["config"]
    assert config["base_domain"] == "a#b"


def test_env_unquoted_backslash_escape(etc, monkeypatch):
    write_env(etc, "PANEL_USER=admin\n" + r"PANEL_PASS=a\ b" + "\n")
    module, _, _ = make_client(monkeypatch)
    assert module.load_env()["PANEL_PASS"] == "a b"


def test_env_trailing_backslash_kept(etc, monkeypatch):
    write_env(etc, "PANEL_USER=admin\n" + "PANEL_PASS=x\\" + "\n")
    module, _, _ = make_client(monkeypatch)
    assert module.load_env()["PANEL_PASS"] == "x\\"


def test_env_unquoted_legacy_hash(etc, monkeypatch):
    write_env(etc, "PANEL_USER=admin\nPANEL_PASS=old#pass\n")
    module, client, _ = make_client(monkeypatch)
    assert module.load_env()["PANEL_PASS"] == "old#pass"
    assert client.get("/api/status", auth=("admin", "old#pass")).status_code == 200


def test_env_unclosed_quote_does_not_break_import(etc, monkeypatch, caplog):
    write_env(etc, 'PANEL_USER=admin\nPANEL_PASS="unclosed\n')
    with caplog.at_level(logging.WARNING, logger="routeweave"):
        module, client, _ = make_client(monkeypatch)
    assert module.load_env()["PANEL_PASS"] == '"unclosed'
    assert client.get("/api/status", auth=("admin", '"unclosed')).status_code == 200
    assert any("Незакрытая кавычка" in record.getMessage() for record in caplog.records)


# ---------------- CSRF ----------------

def test_csrf_foreign_origin_403(panel):
    response = panel.client.post(
        "/api/restart/mihomo", auth=AUTH, headers={"Origin": "http://evil.example"}
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF: чужой Origin"


def test_csrf_same_origin_allowed(panel):
    response = panel.client.post(
        "/api/restart/mihomo", auth=AUTH, headers={"Origin": "http://testserver"}
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_csrf_foreign_referer_403(panel):
    response = panel.client.post(
        "/api/restart/mihomo",
        auth=AUTH,
        headers={"Referer": "http://evil.example/page"},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF: чужой Referer"


def test_csrf_cross_site_fetch_metadata_403(panel):
    response = panel.client.post(
        "/api/restart/mihomo", auth=AUTH, headers={"Sec-Fetch-Site": "cross-site"}
    )
    assert response.status_code == 403
    assert "Sec-Fetch-Site" in response.json()["detail"] or "CSRF" in response.json()["detail"]


def test_csrf_same_site_metadata_allowed(panel):
    response = panel.client.post(
        "/api/restart/mihomo", auth=AUTH, headers={"Sec-Fetch-Site": "same-origin"}
    )
    assert response.status_code == 200


def test_csrf_same_site_none_allowed(panel):
    response = panel.client.post(
        "/api/restart/mihomo", auth=AUTH, headers={"Sec-Fetch-Site": "none"}
    )
    assert response.status_code == 200


def test_csrf_without_any_signal_403(panel):
    """Fail-closed: ни Origin, ни Referer, ни Sec-Fetch-Site, ни XHR — отказ."""
    panel.client.inject_csrf = False
    response = panel.client.post("/api/restart/mihomo", auth=AUTH)
    assert response.status_code == 403
    assert "CSRF" in response.json()["detail"]


def test_csrf_x_requested_with_allows_curl_style(panel):
    panel.client.inject_csrf = False
    response = panel.client.post(
        "/api/lists/geo-custom/apply",
        auth=AUTH,
        headers={"X-Requested-With": "Routeweave"},
    )
    assert response.status_code == 200
    assert response.json() == {"started": True}


def test_csrf_broken_origin_is_403_not_500(panel):
    panel.client.inject_csrf = False
    response = panel.client.post(
        "/api/restart/mihomo", auth=AUTH, headers={"Origin": "http://["}
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF: чужой Origin"


def test_csrf_origin_port_mismatch_403(panel):
    response = panel.client.post(
        "/api/restart/mihomo", auth=AUTH, headers={"Origin": "http://testserver:8080"}
    )
    assert response.status_code == 403


def test_csrf_https_origin_rejected_without_panel_tls(panel):
    """X-Forwarded-Proto не доверяем: схема берётся из PANEL_TLS."""
    response = panel.client.post(
        "/api/restart/mihomo",
        auth=AUTH,
        headers={"Origin": "https://testserver", "X-Forwarded-Proto": "https"},
    )
    assert response.status_code == 403


def test_csrf_get_requests_not_checked(panel):
    panel.client.inject_csrf = False
    response = panel.client.get("/api/jobs/apply", auth=AUTH)
    assert response.status_code == 200


def test_auth_checked_before_csrf(panel):
    response = panel.client.post(
        "/api/restart/mihomo", headers={"Origin": "http://evil.example"}
    )
    assert response.status_code == 401


# ---------------- Host allowlist ----------------

def test_host_unknown_421(panel):
    response = panel.client.get("/api/status", auth=AUTH, headers={"Host": "evil.example"})
    assert response.status_code == 421
    assert "evil.example" not in response.text


def test_host_server_ip_allowed(panel):
    response = panel.client.get(
        "/api/jobs/apply", auth=AUTH, headers={"Host": "192.168.1.10:8080"}
    )
    assert response.status_code == 200


def test_host_localhost_and_ipv6_allowed(panel):
    for host in ("localhost:8080", "127.0.0.1:8080", "[::1]:8080"):
        response = panel.client.get("/api/jobs/apply", auth=AUTH, headers={"Host": host})
        assert response.status_code == 200, host


def test_host_panel_allowed_hosts_env(etc, monkeypatch):
    monkeypatch.setenv("PANEL_ALLOWED_HOSTS", "panel.home,extra.example")
    _module, client, _ = make_client(monkeypatch)
    assert client.get(
        "/api/jobs/apply", auth=AUTH, headers={"Host": "panel.home"}
    ).status_code == 200
    assert client.get(
        "/api/jobs/apply", auth=AUTH, headers={"Host": "extra.example:8080"}
    ).status_code == 200
    assert client.get(
        "/api/jobs/apply", auth=AUTH, headers={"Host": "not-listed.example"}
    ).status_code == 421


# ---------------- Заголовки безопасности ----------------

def test_security_headers_on_index_and_404(panel):
    index = panel.client.get("/", auth=AUTH)
    assert index.status_code == 200
    assert index.headers["content-security-policy"].startswith("default-src 'self'")
    assert index.headers["x-frame-options"] == "DENY"

    missing = panel.client.get("/api/lists/nope", auth=AUTH)
    assert missing.status_code == 404
    assert missing.headers["x-frame-options"] == "DENY"
    assert missing.headers["cache-control"] == "no-store"


def test_security_headers_full_set(panel):
    headers = panel.client.get("/", auth=AUTH).headers
    assert headers["permissions-policy"] == "geolocation=(), camera=(), microphone=()"
    assert headers["cross-origin-opener-policy"] == "same-origin"
    assert headers["cross-origin-resource-policy"] == "same-origin"
    csp = headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp
    assert "object-src 'none'" in csp


def test_ui_is_not_mounted(panel):
    """Zashboard отдаёт mihomo на :9090/ui — панель не проксирует его."""
    response = panel.client.get("/ui/", auth=AUTH)
    assert response.status_code == 404
    csp = response.headers["content-security-policy"]
    assert "connect-src 'self'" in csp
    assert "http:" not in csp


def test_panel_csp_stays_strict(panel):
    response = panel.client.get("/", auth=AUTH)
    assert response.status_code == 200
    csp = response.headers["content-security-policy"]
    assert "connect-src 'self'" in csp
    assert "http:" not in csp
    assert "'unsafe-inline'" not in csp
    assert "frame-ancestors 'none'" in csp
    assert "object-src 'none'" in csp


def test_uixyz_gets_panel_csp(panel):
    """Похожий на /ui путь не должен получать ослабленную CSP."""
    response = panel.client.get("/uixyz", auth=AUTH)
    assert response.status_code in (200, 404)
    csp = response.headers["content-security-policy"]
    assert "connect-src 'self'" in csp
    assert "http:" not in csp
    assert "'unsafe-inline'" not in csp


def test_index_has_no_zashboard_link(panel):
    html = panel.client.get("/", auth=AUTH).text
    assert 'href="/ui' not in html
    assert "9090/ui" in html


def test_index_and_assets_have_no_inline_code(panel):
    html = panel.client.get("/", auth=AUTH).text
    assert "<style" not in html
    assert "<script>" not in html
    assert 'href="/static/app.css"' in html
    assert 'src="/static/app.js"' in html

    js = panel.client.get("/static/app.js", auth=AUTH)
    assert js.status_code == 200
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert forbidden not in js.text

    css = panel.client.get("/static/app.css", auth=AUTH)
    assert css.status_code == 200


def test_js_has_csrf_header_and_payload_snapshot(panel):
    js = panel.client.get("/static/app.js", auth=AUTH).text
    assert "X-Requested-With" in js
    assert "'Routeweave'" in js
    assert "const payload" in js
    assert "encodeURIComponent(secret)" in js
    assert "innerHTML" not in js


# ---------------- Списки: валидация и запись ----------------

def test_list_validation_rejects_bad_lines(panel):
    body = "# комментарий\n+.good.com\n\nbad..dom\n-x.com\nплохой.домен\nunder_score.com\n"
    response = panel.client.put("/api/lists/geo-custom", content=body, auth=AUTH)
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("Некорректные строки (первые 3): ")
    assert "4: 'bad..dom'" in detail
    assert "5: '-x.com'" in detail
    assert "6: 'плохой.домен'" in detail
    assert "7:" not in detail


def test_list_put_valid_and_atomic(panel):
    body = "+.good.com\n#comment\n\nexample.COM\n"
    response = panel.client.put("/api/lists/geo-custom", content=body, auth=AUTH)
    assert response.status_code == 200
    assert response.json()["ok"] is True

    target = panel.etc / "lists" / "geo-custom.txt"
    assert target.read_text(encoding="utf-8") == body
    assert oct(target.stat().st_mode & 0o777) == "0o644"
    assert list((panel.etc / "lists").glob(".tmp-*")) == []


def test_list_put_too_large_413(panel):
    response = panel.client.put("/api/lists/geo-custom", content="a" * 200_001, auth=AUTH)
    assert response.status_code == 413
    assert response.json()["detail"] == "Список больше 200 КБ"
    assert not (panel.etc / "lists" / "geo-custom.txt").exists()


def test_list_put_chunked_too_large_413(panel):
    """Chunked-тело без Content-Length не обходит лимит: 413 и без записи."""
    def chunks():
        for _ in range(3):
            yield b"a" * 100_000

    response = panel.client.put("/api/lists/geo-custom", content=chunks(), auth=AUTH)
    assert response.status_code == 413
    assert response.json()["detail"] == "Список больше 200 КБ"
    assert not (panel.etc / "lists" / "geo-custom.txt").exists()


def test_list_get_too_large_413(panel):
    target = panel.etc / "lists" / "geo-custom.txt"
    target.write_text("#" + "a" * 200_001 + "\n", encoding="utf-8")
    response = panel.client.get("/api/lists/geo-custom", auth=AUTH)
    assert response.status_code == 413
    assert response.json()["detail"] == "Список больше 200 КБ"


@pytest.mark.parametrize(
    ("domain", "valid"),
    [
        ("a-.com", False),
        ("a.b-.com", False),
        ("-a.com", False),
        ("a..com", False),
        ("a_b.com", False),
        ("a.com", True),
        ("a-b.com", True),
        ("+.ok.com", True),
        ("*.ok.com", True),
        ("sub.a-b.example.com", True),
        ("1a.com", True),
    ],
)
def test_domain_label_validation(panel, domain, valid):
    assert panel.module._valid_domain(domain) is valid


def test_list_put_rejects_trailing_hyphen_label(panel):
    response = panel.client.put("/api/lists/geo-custom", content="a-.com\n", auth=AUTH)
    assert response.status_code == 400
    assert "1: 'a-.com'" in response.json()["detail"]
    assert not (panel.etc / "lists" / "geo-custom.txt").exists()


def test_list_get_unknown_404(panel):
    assert panel.client.get("/api/lists/nope", auth=AUTH).status_code == 404


def test_list_get_does_not_follow_symlink(panel, tmp_path, monkeypatch):
    """Симлинк из LISTS_DIR наружу не читается и цель не раскрывается."""
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET-LEAK\n", encoding="utf-8")
    lists_dir = tmp_path / "lists"
    lists_dir.mkdir()
    (lists_dir / "geo-custom.txt").symlink_to(secret)
    monkeypatch.setattr(panel.module, "LISTS_DIR", lists_dir)

    response = panel.client.get("/api/lists/geo-custom", auth=AUTH)
    assert response.status_code in (400, 404)
    assert "SECRET-LEAK" not in response.text
    assert str(secret) not in response.text
    assert str(tmp_path) not in response.text


def test_list_get_regular_file_content(panel):
    target = panel.etc / "lists" / "geo-custom.txt"
    target.write_text("+.good.com\nexample.com\n", encoding="utf-8")
    response = panel.client.get("/api/lists/geo-custom", auth=AUTH)
    assert response.status_code == 200
    assert response.json() == {
        "name": "geo-custom",
        "content": "+.good.com\nexample.com\n",
    }


def test_list_get_missing_file_returns_empty(panel):
    response = panel.client.get("/api/lists/dpi", auth=AUTH)
    assert response.status_code == 200
    assert response.json() == {"name": "dpi", "content": ""}


def test_list_get_non_regular_file_400(panel):
    # Каталог на месте файла списка: не обычный файл — нейтральный 400.
    (panel.etc / "lists" / "geo-custom.txt").mkdir()
    response = panel.client.get("/api/lists/geo-custom", auth=AUTH)
    assert response.status_code == 400
    assert "Список недоступен" in response.json()["detail"]


def test_list_put_unknown_404(panel):
    assert panel.client.put("/api/lists/nope", content="a.com\n", auth=AUTH).status_code == 404


# ---------------- Применение списков ----------------

def test_apply_runs_in_background_and_reports_job(panel):
    response = panel.client.post("/api/lists/geo-custom/apply", auth=AUTH)
    assert response.status_code == 200
    assert response.json() == {"started": True}

    job = panel.client.get("/api/jobs/apply", auth=AUTH)
    assert job.status_code == 200
    data = job.json()
    assert data["running"] is False
    assert data["ok"] is True
    assert data["started_at"] is not None
    assert data["finished_at"] is not None
    assert data["detail"]
    assert ["sudo", "-n", "/usr/local/sbin/routeweave-update-lists.sh"] in panel.calls


def test_apply_dpi_uses_zapret_apply(panel):
    response = panel.client.post("/api/lists/dpi/apply", auth=AUTH)
    assert response.status_code == 200
    job = panel.client.get("/api/jobs/apply", auth=AUTH).json()
    assert job["ok"] is True
    assert ["sudo", "-n", panel.module.ZAPRET_APPLY] in panel.calls
    # updater запускается внутри helper'а, а не отдельным вызовом панели.
    assert ["sudo", "-n", panel.module.UPDATER] not in panel.calls


def test_apply_conflict_when_running(panel):
    panel.module.JOB.update(running=True, started_at="2026-01-01T00:00:00+00:00")
    try:
        response = panel.client.post("/api/lists/geo-custom/apply", auth=AUTH)
    finally:
        panel.module.JOB.update(running=False)
    assert response.status_code == 409
    assert response.json()["detail"] == "Применение уже идёт"


def test_apply_failure_sets_job_error(etc, monkeypatch):
    def failing(args, timeout=60):
        return subprocess.CompletedProcess(args, 1, "", "updater: нет прав")

    _module, client, _ = make_client(monkeypatch, handler=failing)
    client.post("/api/lists/geo-custom/apply", auth=AUTH)
    job = client.get("/api/jobs/apply", auth=AUTH).json()
    assert job["running"] is False
    assert job["ok"] is False
    assert "updater" in job["detail"]


# ---------------- Статус и sudo allowlist ----------------

def _clear_status_cache(module):
    module.STATUS_CACHE.update({"at": None, "payload": None})


def test_status_reports_config_and_tgws_state(panel):
    response = panel.client.get("/api/status", auth=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["config"]["server_ip"] == "192.168.1.10"
    assert data["config"]["tg_link_ip"] == "192.168.1.10"
    assert data["config"]["tg_link"] is None
    assert data["config"]["wg_subnet"] == "10.66.66.0/24"
    assert data["services"]["routeweave-tgwsproxy"] == "running"


def test_status_reports_freeturn_service(panel):
    data = panel.client.get("/api/status", auth=AUTH).json()
    # Юнит FreeTurn активен по стабу run_cmd; старого ключа wdtt быть не должно.
    assert data["services"]["free-turn-proxy"] == "active"
    assert "wdtt" not in data["services"]


def test_status_freeturn_service_maps_svc_active(panel, monkeypatch):
    """Статус FreeTurn берётся из svc_active, а не из захардкоженного значения."""
    called = []

    def fake_svc_active(unit):
        called.append(unit)
        return "inactive" if unit == "free-turn-proxy" else "active"

    monkeypatch.setattr(panel.module, "svc_active", fake_svc_active)
    _clear_status_cache(panel.module)
    data = panel.client.get("/api/status", auth=AUTH).json()
    assert "free-turn-proxy" in called
    assert data["services"]["free-turn-proxy"] == "inactive"


def test_freeturn_version_read_from_file(etc, monkeypatch):
    (etc / "freeturn-version").write_text("v5.0.0  \nвторая строка\n", encoding="utf-8")
    module, client, _ = make_client(monkeypatch)
    assert module.freeturn_version() == "v5.0.0"
    data = client.get("/api/status", auth=AUTH).json()
    assert data["config"]["freeturn_version"] == "v5.0.0"


def test_freeturn_version_missing_or_empty(etc, monkeypatch):
    module, client, _ = make_client(monkeypatch)
    assert module.freeturn_version() == "—"
    assert client.get("/api/status", auth=AUTH).json()["config"]["freeturn_version"] == "—"
    # Пустой файл — тоже «—», а не пустая строка в конфиге.
    (etc / "freeturn-version").write_text("\n", encoding="utf-8")
    assert module.freeturn_version() == "—"


def test_status_tg_link_with_secret(etc, monkeypatch):
    content = ENV_CONTENT + "TG_SECRET=deadbeef\nTG_LINK_IP=203.0.113.5\n"
    (etc / ".env").write_text(content, encoding="utf-8")
    _module, client, _ = make_client(monkeypatch)
    data = client.get("/api/status", auth=AUTH).json()
    assert data["config"]["tg_link_ip"] == "203.0.113.5"
    assert data["config"]["tg_link"] == "tg://proxy?server=203.0.113.5&port=1443&secret=deadbeef"


def test_status_tg_link_secret_percent_encoded(etc, monkeypatch):
    content = ENV_CONTENT + "TG_SECRET=a&b#c\nTG_LINK_IP=203.0.113.5\n"
    (etc / ".env").write_text(content, encoding="utf-8")
    _module, client, _ = make_client(monkeypatch)
    link = client.get("/api/status", auth=AUTH).json()["config"]["tg_link"]
    assert "secret=a%26b%23c" in link
    assert "#" not in link
    assert "server=203.0.113.5" in link


def test_status_cached_and_single_flight(etc, monkeypatch):
    """Два параллельных запроса считают статус один раз; после TTL — снова."""
    module, client, _ = make_client(monkeypatch)
    counter = {"n": 0}
    counter_lock = threading.Lock()

    def heavy(path, method="GET"):
        with counter_lock:
            counter["n"] += 1
        time.sleep(0.2)
        return 200, "test"

    monkeypatch.setattr(module, "mihomo_api", heavy)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(client.get, "/api/status", auth=AUTH) for _ in range(2)]
        responses = [future.result(timeout=15) for future in futures]
    assert all(response.status_code == 200 for response in responses)
    assert counter["n"] == 1

    # В пределах TTL — из кэша, тяжёлая функция не вызывается.
    assert client.get("/api/status", auth=AUTH).status_code == 200
    assert counter["n"] == 1

    # TTL истёк (в тесте сдвигаем отметку) — статус считается заново.
    module.STATUS_CACHE["at"] = None
    assert client.get("/api/status", auth=AUTH).status_code == 200
    assert counter["n"] == 2


def test_status_cache_returns_copy(panel):
    data = panel.client.get("/api/status", auth=AUTH).json()
    data["services"]["mihomo"] = "изменено"
    data["config"]["server_ip"] = "0.0.0.0"
    fresh = panel.client.get("/api/status", auth=AUTH).json()
    assert fresh["services"]["mihomo"] == "active"
    assert fresh["config"]["server_ip"] == "192.168.1.10"


def test_status_concurrency_limited_429(panel):
    assert panel.module.STATUS_SEM.acquire(blocking=False)
    assert panel.module.STATUS_SEM.acquire(blocking=False)
    try:
        response = panel.client.get("/api/status", auth=AUTH)
    finally:
        panel.module.STATUS_SEM.release()
        panel.module.STATUS_SEM.release()
    assert response.status_code == 429


def test_probe_concurrency_limited_429(panel):
    assert panel.module.PROBE_SEM.acquire(blocking=False)
    try:
        response = panel.client.post("/api/probe", auth=AUTH)
    finally:
        panel.module.PROBE_SEM.release()
    assert response.status_code == 429


def test_probes_last_updated_under_lock(panel, monkeypatch):
    results = {"x": {"ok": True, "detail": "ok"}}
    monkeypatch.setattr(panel.module, "PROBES", {"x": lambda: results["x"]})
    response = panel.client.post("/api/probe", auth=AUTH)
    assert response.status_code == 200
    assert response.json()["results"]["x"] == results["x"]
    assert panel.module.PROBES_LAST["results"]["x"] == results["x"]


def test_rate_limit_per_ip_429(etc, monkeypatch):
    # install.sh пишет PANEL_RATE_LIMIT в формате N/M.
    monkeypatch.setenv("PANEL_RATE_LIMIT", "3/60")
    _module, client, _ = make_client(monkeypatch)
    for _ in range(3):
        assert client.get("/api/jobs/apply", auth=AUTH).status_code == 200
    response = client.get("/api/jobs/apply", auth=AUTH)
    assert response.status_code == 429
    assert response.json()["detail"] == "Слишком много запросов"


def test_rate_limit_plain_integer_and_garbage(etc, monkeypatch):
    monkeypatch.setenv("PANEL_RATE_LIMIT", "garbage")
    module, _client, _ = make_client(monkeypatch)
    assert (module.PANEL_RATE_LIMIT, module.PANEL_RATE_WINDOW) == (120, 60)
    assert module._parse_rate_limit("7/5", 120, 60) == (7, 5)
    assert module._parse_rate_limit("7", 120, 60) == (7, 60)
    assert module._parse_rate_limit("0/5", 120, 60) == (120, 60)


def test_rate_limit_new_keys_do_not_reset_existing(panel, monkeypatch):
    """Поток новых ключей вытесняет самые старые, но не обнуляет все окна."""
    module = panel.module
    monkeypatch.setattr(module, "RATE_MAX_KEYS", 3)
    buckets = {}
    limit, window = 2, 60

    for key in ("a", "b", "c"):
        assert module._rate_limited(buckets, key, limit, window) is False
        assert module._rate_limited(buckets, key, limit, window) is False
        assert module._rate_limited(buckets, key, limit, window) is True
    assert len(buckets) <= module.RATE_MAX_KEYS == 3

    # Новый ключ: место освобождается вытеснением одного самого старого окна.
    assert module._rate_limited(buckets, "d", limit, window) is False
    assert len(buckets) <= module.RATE_MAX_KEYS
    assert "d" in buckets

    # Окна существующих ключей не сброшены: лимит по-прежнему исчерпан.
    assert module._rate_limited(buckets, "b", limit, window) is True
    assert module._rate_limited(buckets, "c", limit, window) is True


def test_rate_limit_prune_removes_only_expired(panel, monkeypatch):
    module = panel.module
    monkeypatch.setattr(module, "RATE_MAX_KEYS", 1)
    buckets = {
        "old": module.deque([time.monotonic() - 3600]),
        "fresh": module.deque([time.monotonic()]),
    }
    module._prune_buckets(buckets, time.monotonic(), 60)
    assert "old" not in buckets
    assert "fresh" in buckets
    assert len(buckets) == module.RATE_MAX_KEYS


def test_rate_limit_cap_via_http(etc, monkeypatch):
    """Новый ключ не обнуляет окна: старый ключ остаётся, лимит клиента — 429."""
    monkeypatch.setenv("PANEL_RATE_LIMIT", "1/60")
    module, client, _ = make_client(monkeypatch)
    monkeypatch.setattr(module, "RATE_MAX_KEYS", 2)
    now = time.monotonic()
    module.RATE_BUCKETS["203.0.113.9"] = module.deque([now - 10])
    module.RATE_BUCKETS["198.51.100.7"] = module.deque([now - 5])

    assert client.get("/api/jobs/apply", auth=AUTH).status_code == 200
    assert len(module.RATE_BUCKETS) <= module.RATE_MAX_KEYS
    # Вытеснен только самый старый ключ, остальные окна сохранены.
    assert "198.51.100.7" in module.RATE_BUCKETS

    assert client.get("/api/jobs/apply", auth=AUTH).status_code == 429


def test_auth_failure_rate_limit_429(etc, monkeypatch):
    monkeypatch.setenv("PANEL_AUTH_RATE_LIMIT", "2")
    _module, client, _ = make_client(monkeypatch)
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status").status_code == 429


@pytest.mark.parametrize(
    "state",
    ["running", "exited", "absent", "created", "restarting", "paused", "dead"],
)
def test_tgws_state_whitelist(panel, monkeypatch, state):
    def fake_run_cmd(args, timeout=60):
        return subprocess.CompletedProcess(args, 0, state + "\n", "")

    monkeypatch.setattr(panel.module, "run_cmd", fake_run_cmd)
    assert panel.module.tgws_state() == state
    expected = state in {"running", "created", "restarting", "paused"}
    assert panel.module.tgws_enabled() is expected


def test_tgws_state_unknown_word(panel, monkeypatch):
    monkeypatch.setattr(
        panel.module, "run_cmd", lambda args, timeout=60: subprocess.CompletedProcess(args, 0, "weird\n", "")
    )
    assert panel.module.tgws_state() == "unknown"
    assert panel.module.tgws_enabled() is False


def test_apply_rollback_when_add_task_fails(panel, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("background сломан")

    monkeypatch.setattr(panel.module.BackgroundTasks, "add_task", boom)
    response = panel.client.post("/api/lists/geo-custom/apply", auth=AUTH)
    assert response.status_code == 500
    assert panel.module.JOB["running"] is False


# ---------------- Tailscale: статус, оценка скорости, отказ helper'а ----------------

def _tailscale_calls(calls):
    """Вызовы helper'а Tailscale (путь — отдельный элемент списка аргументов)."""
    return [
        call
        for call in calls
        if any("routeweave-tailscale-state.sh" in part for part in call)
    ]


def _safe_tailscale_handler(override):
    """Обёртка default_handler: helper Tailscale отвечает через override."""

    def handler(args, timeout=60):
        if " ".join(args).endswith("routeweave-tailscale-state.sh"):
            return override(args)
        return default_handler(args, timeout)

    return handler


def _assert_tailscale_unknown(data):
    tailscale = data["tailscale"]
    assert tailscale["installed"] is False
    assert tailscale["daemon"] == "unknown"
    assert tailscale["error"]
    assert data["services"]["tailscaled"] == "unknown"


def test_status_reports_tailscale(panel):
    response = panel.client.get("/api/status", auth=AUTH)
    assert response.status_code == 200
    data = response.json()

    tailscale = data["tailscale"]
    expected_types = {
        "installed": bool,
        "daemon": str,
        "backend": str,
        "self_ip": str,
        "advertised": bool,
        "approved": bool,
        "peers": int,
        "iface": str,
        "rx_bytes": int,
        "tx_bytes": int,
        "error": str,
        "rx_rate": int,
        "tx_rate": int,
    }
    for name, expected in expected_types.items():
        assert name in tailscale, name
        assert isinstance(tailscale[name], expected), name

    assert tailscale["installed"] is True
    assert tailscale["daemon"] == "active"
    assert tailscale["backend"] == "Running"
    assert tailscale["self_ip"] == "100.64.0.10"
    assert tailscale["advertised"] is True
    assert tailscale["approved"] is True
    assert tailscale["peers"] == 1
    assert tailscale["iface"] == "tailscale0"
    assert tailscale["rx_bytes"] == 1000
    assert tailscale["tx_bytes"] == 2000
    assert tailscale["error"] == ""
    assert data["services"]["tailscaled"] == "active"

    helper_calls = _tailscale_calls(panel.calls)
    assert len(helper_calls) == 1
    assert helper_calls[0][:2] == ["sudo", "-n"]

    # Первый опрос: предыдущих счётчиков нет — скорость неизвестна, но не ошибка.
    assert tailscale["rx_rate"] == 0
    assert tailscale["tx_rate"] == 0


def test_tailscale_rates_second_poll(etc, monkeypatch):
    counters = {"rx": 1000, "tx": 2000}

    def handler(args, timeout=60):
        joined = " ".join(args)
        if "is-active" in args:
            return subprocess.CompletedProcess(args, 0, "active\n", "")
        if joined.endswith("routeweave-tgws-state.sh"):
            return subprocess.CompletedProcess(args, 0, "running\n", "")
        if joined.endswith("routeweave-tailscale-state.sh"):
            payload = dict(
                TAILSCALE_FIELDS,
                rx_bytes=counters["rx"],
                tx_bytes=counters["tx"],
            )
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        return subprocess.CompletedProcess(args, 0, "", "")

    module, client, _ = make_client(monkeypatch, handler=handler)
    times = iter([100.0, 102.0, 106.0])
    monkeypatch.setattr(module, "_tailscale_now", lambda: next(times))

    first = client.get("/api/status", auth=AUTH).json()["tailscale"]
    assert (first["rx_rate"], first["tx_rate"]) == (0, 0)

    # +1000 Б за 2 с и +2000 Б за 2 с.
    counters["rx"] += 1000
    counters["tx"] += 2000
    _clear_status_cache(module)
    second = client.get("/api/status", auth=AUTH).json()["tailscale"]
    assert second["rx_bytes"] == 2000
    assert second["tx_bytes"] == 4000
    assert (second["rx_rate"], second["tx_rate"]) == (500, 1000)

    # Счётчики сброшены (интерфейс пересоздан) — деление на отрицательную
    # дельту запрещено, скорость остаётся нулевой.
    counters["rx"] = 500
    counters["tx"] = 600
    _clear_status_cache(module)
    third = client.get("/api/status", auth=AUTH).json()["tailscale"]
    assert (third["rx_rate"], third["tx_rate"]) == (0, 0)


def test_tailscale_helper_failure_is_safe(etc, monkeypatch):
    def failing(args):
        return subprocess.CompletedProcess(args, 1, "", "helper: ошибка")

    _module, client, _ = make_client(
        monkeypatch, handler=_safe_tailscale_handler(failing)
    )
    response = client.get("/api/status", auth=AUTH)
    assert response.status_code == 200
    _assert_tailscale_unknown(response.json())


def test_tailscale_helper_missing_127(etc, monkeypatch):
    def missing(args):
        return subprocess.CompletedProcess(args, 127, "", "FileNotFoundError")

    _module, client, _ = make_client(
        monkeypatch, handler=_safe_tailscale_handler(missing)
    )
    response = client.get("/api/status", auth=AUTH)
    assert response.status_code == 200
    _assert_tailscale_unknown(response.json())


def test_tailscale_helper_garbage_json(etc, monkeypatch):
    def garbage(args):
        return subprocess.CompletedProcess(args, 0, "not json", "")

    _module, client, _ = make_client(
        monkeypatch, handler=_safe_tailscale_handler(garbage)
    )
    response = client.get("/api/status", auth=AUTH)
    assert response.status_code == 200
    _assert_tailscale_unknown(response.json())


def test_tailscale_card_static_assets(panel):
    html = panel.client.get("/", auth=AUTH).text
    js = panel.client.get("/static/app.js", auth=AUTH).text

    for token in ("tailscaled", "renderTailscale", "ts-card", "i-globe"):
        assert token in js, token
    for token in ('id="ts-card"', 'id="ts-list"', "i-globe"):
        assert token in html, token

    # Карточка строится через DOM API: inline-HTML и document.write запрещены.
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert forbidden not in js


def test_privileged_calls_only_sudo(panel):
    panel.client.get("/api/status", auth=AUTH)
    panel.client.post("/api/restart/mihomo", auth=AUTH)
    panel.client.post("/api/restart/tgwsproxy", auth=AUTH)
    panel.client.post("/api/apply/zapret", auth=AUTH)
    for call in panel.calls:
        if call[:2] == ["systemctl", "is-active"]:
            continue
        assert call[:2] == ["sudo", "-n"], call


def test_sudo_failure_returns_502(etc, monkeypatch):
    def failing(args, timeout=60):
        if "is-active" in args:
            return subprocess.CompletedProcess(args, 0, "inactive", "")
        if " ".join(args).endswith("routeweave-tgws-state.sh"):
            return subprocess.CompletedProcess(args, 0, "absent", "")
        return subprocess.CompletedProcess(args, 1, "", "sudo: пароль не требуется")

    _module, client, _ = make_client(monkeypatch, handler=failing)
    response = client.post("/api/restart/mihomo", auth=AUTH)
    assert response.status_code == 502
    assert "пароль не требуется" in response.json()["detail"]


# ---------------- Профили zapret: API и стратегии ----------------

def write_default_zapret(panel, extra: str = "") -> Path:
    path = panel.etc / "zapret.conf"
    path.write_text(
        "# default\n"
        "QNUM=200\n"
        "DESYNC=fake,multidisorder\n"
        "FOOLING=md5sig\n"
        'EXTRA="--dpi-desync-repeats=11"\n'
        "AUTOTTL_ARG=\n"
        "TTL_ARG=\n" + extra,
        encoding="utf-8",
    )
    return path


def write_zapret_profile(
    panel,
    name: str = "split",
    list_name: str = "dpi-split.txt",
    qnum: str = "201",
    desync: str = "multisplit",
    fooling: str = "none",
    extra: str = "--dpi-desync-split-pos=1",
) -> Path:
    profile_dir = panel.etc / "zapret.d"
    profile_dir.mkdir(exist_ok=True)
    path = profile_dir / f"{name}.conf"
    path.write_text(
        f"LIST={list_name}\nQNUM={qnum}\nDESYNC={desync}\nFOOLING={fooling}\n"
        f'EXTRA="{extra}"\nAUTOTTL_ARG=\nTTL_ARG=\n',
        encoding="utf-8",
    )
    return path


def test_zapret_profiles_get_default_and_profile(panel):
    write_default_zapret(panel)
    write_zapret_profile(panel)
    (panel.etc / "lists" / "dpi.txt").write_text(
        "+.reddit.com\n", encoding="utf-8"
    )
    (panel.etc / "lists" / "dpi-split.txt").write_text(
        "+.www.reddit.com\n", encoding="utf-8"
    )

    response = panel.client.get("/api/zapret/profiles", auth=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["warnings"] == []
    assert [item["name"] for item in data["profiles"]] == ["default", "split"]

    default, split = data["profiles"]
    assert default == {
        "name": "default",
        "list": "dpi.txt",
        "qnum": "200",
        "desync": "fake,multidisorder",
        "fooling": "md5sig",
        "extra": "--dpi-desync-repeats=11",
        "autottl": "",
        "ttl": "",
        "unit": "zapret-nfqws",
        "active": "active",
        "order": 0,
    }
    assert split["name"] == "split"
    assert split["list"] == "dpi-split.txt"
    assert split["qnum"] == "201"
    assert split["unit"] == "zapret-nfqws@split"
    assert split["order"] == 1
    assert "error" not in split


def test_zapret_profiles_broken_profile_is_not_500(panel):
    write_default_zapret(panel)
    profile_dir = panel.etc / "zapret.d"
    profile_dir.mkdir()
    (profile_dir / "broken.conf").write_text("LIST=dpi-split.txt\nQNUM=201\n", encoding="utf-8")

    response = panel.client.get("/api/zapret/profiles", auth=AUTH)

    assert response.status_code == 200
    broken = response.json()["profiles"][1]
    assert broken["name"] == "broken"
    assert "DESYNC" in broken["error"]


def test_zapret_profiles_get_without_conf_has_error(panel):
    response = panel.client.get("/api/zapret/profiles", auth=AUTH)

    assert response.status_code == 200
    default = response.json()["profiles"][0]
    assert default["list"] == "dpi.txt"
    assert "zapret.conf" in default["error"]


def test_zapret_profile_put_default_uses_helper_and_keeps_file(panel):
    conf = write_default_zapret(panel)
    before = conf.read_bytes()

    response = panel.client.put(
        "/api/zapret/profiles/default",
        json={
            "desync": "multisplit",
            "fooling": "none",
            "extra": "--dpi-desync-split-pos=1 --dpi-desync-fwmark=$NFQWS_MARK",
        },
        auth=AUTH,
    )

    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert response.json()["profile"]["name"] == "default"
    assert conf.read_bytes() == before, "панель не должна писать zapret.conf напрямую"
    assert [
        "sudo",
        "-n",
        panel.module.ZAPRET_PROFILE_SET,
        "default",
        "--desync",
        "multisplit",
        "--fooling",
        "none",
        "--extra",
        "--dpi-desync-split-pos=1 --dpi-desync-fwmark=$NFQWS_MARK",
    ] in panel.calls


def test_zapret_profile_put_named_profile_uses_helper(panel):
    write_default_zapret(panel)
    conf = write_zapret_profile(panel)
    before = conf.read_bytes()

    response = panel.client.put(
        "/api/zapret/profiles/split",
        json={
            "desync": "hostfakesplit",
            "fooling": "md5sig",
            "extra": "--dpi-desync-split-pos=1",
            "autottl": "1-2",
            "ttl": "5",
        },
        auth=AUTH,
    )

    assert response.status_code == 200, response.text
    assert response.json()["profile"]["name"] == "split"
    assert conf.read_bytes() == before, "панель не должна писать профиль напрямую"
    call = next(
        item for item in panel.calls if panel.module.ZAPRET_PROFILE_SET in item
    )
    assert call == [
        "sudo",
        "-n",
        panel.module.ZAPRET_PROFILE_SET,
        "split",
        "--desync",
        "hostfakesplit",
        "--fooling",
        "md5sig",
        "--extra",
        "--dpi-desync-split-pos=1",
        "--autottl",
        "1-2",
        "--ttl",
        "5",
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"desync": "evil", "fooling": "none", "extra": ""},
        {"desync": "multisplit", "fooling": "evil", "extra": ""},
        {"desync": "multisplit", "fooling": "none", "extra": "x;id"},
        {"desync": "multisplit", "fooling": "none", "extra": "x$(id)"},
        {"desync": "multisplit", "fooling": "none", "extra": "x`id`"},
        {"desync": "multisplit", "fooling": "none"},
        {"desync": 1, "fooling": "none", "extra": ""},
    ],
)
def test_zapret_profile_put_rejects_invalid_values(panel, payload):
    write_default_zapret(panel)

    response = panel.client.put(
        "/api/zapret/profiles/default", json=payload, auth=AUTH
    )

    assert response.status_code == 400, response.text
    assert not any(panel.module.ZAPRET_PROFILE_SET in call for call in panel.calls)


def test_zapret_profile_put_body_limit(panel):
    write_default_zapret(panel)

    response = panel.client.put(
        "/api/zapret/profiles/default",
        content=b"{" + b"x" * 5000,
        auth=AUTH,
    )

    assert response.status_code == 413
    assert response.json()["detail"] == "Тело запроса больше 4 КБ"


@pytest.mark.parametrize("name", ["split", "Bad", "../split"])
def test_zapret_profile_put_unknown_404(panel, name):
    write_default_zapret(panel)

    response = panel.client.put(
        f"/api/zapret/profiles/{name}",
        json={"desync": "multisplit", "fooling": "none", "extra": ""},
        auth=AUTH,
    )

    assert response.status_code == 404


def test_zapret_profile_put_helper_failure_502(etc, monkeypatch):
    def failing(args, timeout=60):
        if "is-active" in args:
            return subprocess.CompletedProcess(args, 0, "active\n", "")
        if any("routeweave-zapret-profile-set.sh" in arg for arg in args):
            return subprocess.CompletedProcess(args, 1, "", "helper: bad value")
        return subprocess.CompletedProcess(args, 0, "", "")

    _module, client, _ = make_client(monkeypatch, handler=failing)
    (etc / "zapret.conf").write_text(
        "QNUM=200\nDESYNC=fake,multidisorder\nFOOLING=md5sig\n", encoding="utf-8"
    )

    response = client.put(
        "/api/zapret/profiles/default",
        json={"desync": "multisplit", "fooling": "none", "extra": ""},
        auth=AUTH,
    )

    assert response.status_code == 502
    assert "helper: bad value" in response.json()["detail"]


def test_dpi_split_list_get_missing_is_empty(panel):
    response = panel.client.get("/api/lists/dpi-split", auth=AUTH)
    assert response.status_code == 200
    assert response.json() == {"name": "dpi-split", "content": ""}


def test_dpi_split_list_put_writes_file(panel):
    response = panel.client.put(
        "/api/lists/dpi-split", content="+.reddit.com\n+.workers.dev\n", auth=AUTH
    )

    assert response.status_code == 200, response.text
    assert (panel.etc / "lists" / "dpi-split.txt").read_text(encoding="utf-8") == (
        "+.reddit.com\n+.workers.dev\n"
    )


def test_apply_dpi_split_uses_zapret_apply(panel):
    response = panel.client.post("/api/lists/dpi-split/apply", auth=AUTH)
    assert response.status_code == 200

    job = panel.client.get("/api/jobs/apply", auth=AUTH).json()
    assert job["ok"] is True
    assert ["sudo", "-n", panel.module.ZAPRET_APPLY] in panel.calls
    assert ["sudo", "-n", panel.module.UPDATER] not in panel.calls


def test_zapret_apply_endpoint_uses_job(panel):
    response = panel.client.post("/api/zapret/apply", auth=AUTH)
    assert response.status_code == 200
    assert response.json() == {"started": True}

    job = panel.client.get("/api/jobs/apply", auth=AUTH).json()
    assert job["running"] is False
    assert job["ok"] is True
    assert ["sudo", "-n", panel.module.ZAPRET_APPLY] in panel.calls


def test_zapret_warnings_dpi_overlap_is_normal(panel):
    write_default_zapret(panel)
    write_zapret_profile(panel)
    (panel.etc / "lists" / "dpi.txt").write_text(
        "+.reddit.com\n+.youtube.com\n", encoding="utf-8"
    )
    (panel.etc / "lists" / "dpi-split.txt").write_text(
        "+.reddit.com\n+.www.reddit.com\n", encoding="utf-8"
    )

    response = panel.client.get("/api/zapret/profiles", auth=AUTH)

    assert response.status_code == 200
    # Пересечение dpi.txt с профильным списком — штатное состояние:
    # домены профиля вычитаются из hostlist default и обрабатываются профилем.
    assert response.json()["warnings"] == []


def test_zapret_warnings_domain_missing_from_dpi(panel):
    write_default_zapret(panel)
    write_zapret_profile(panel)
    (panel.etc / "lists" / "dpi.txt").write_text(
        "+.youtube.com\n", encoding="utf-8"
    )
    (panel.etc / "lists" / "dpi-split.txt").write_text(
        "+.reddit.com\n+.www.reddit.com\n", encoding="utf-8"
    )

    response = panel.client.get("/api/zapret/profiles", auth=AUTH)

    assert response.status_code == 200
    assert response.json()["warnings"] == [
        (
            "домен reddit.com есть в dpi-split.txt, но отсутствует в dpi.txt — "
            "он не исключается из geo.txt, и если geo.txt его содержит, "
            "при заданном SOCKS_URL mihomo отправит его через SOCKS мимо zapret; "
            "добавьте reddit.com в dpi.txt"
        ),
        (
            "домен www.reddit.com есть в dpi-split.txt, но отсутствует в dpi.txt — "
            "он не исключается из geo.txt, и если geo.txt его содержит, "
            "при заданном SOCKS_URL mihomo отправит его через SOCKS мимо zapret; "
            "добавьте www.reddit.com в dpi.txt"
        ),
    ]


def test_zapret_warnings_missing_or_empty_profile_list(panel):
    write_default_zapret(panel)
    write_zapret_profile(panel, name="empty", list_name="empty.txt", qnum="201")
    write_zapret_profile(panel, name="missing", list_name="missing.txt", qnum="202")
    (panel.etc / "lists" / "dpi.txt").write_text(
        "+.youtube.com\n", encoding="utf-8"
    )
    (panel.etc / "lists" / "empty.txt").write_text("# пусто\n", encoding="utf-8")

    response = panel.client.get("/api/zapret/profiles", auth=AUTH)

    assert response.status_code == 200
    assert response.json()["warnings"] == [
        (
            "профиль empty: список empty.txt отсутствует или пуст — домены профиля "
            "не десинкаются стратегией профиля; их обработает default "
            "(fake,multidisorder), что для Reddit/Workers не работает"
        ),
        (
            "профиль missing: список missing.txt отсутствует или пуст — домены профиля "
            "не десинкаются стратегией профиля; их обработает default "
            "(fake,multidisorder), что для Reddit/Workers не работает"
        ),
    ]


def test_zapret_warnings_duplicate_between_profile_lists(panel):
    write_default_zapret(panel)
    write_zapret_profile(panel, name="alpha", list_name="alpha.txt", qnum="201")
    write_zapret_profile(panel, name="beta", list_name="beta.txt", qnum="202")
    (panel.etc / "lists" / "dpi.txt").write_text(
        "+.reddit.com\n+.youtube.com\n", encoding="utf-8"
    )
    (panel.etc / "lists" / "alpha.txt").write_text(
        "+.www.reddit.com\n", encoding="utf-8"
    )
    (panel.etc / "lists" / "beta.txt").write_text(
        "+.reddit.com\n", encoding="utf-8"
    )

    response = panel.client.get("/api/zapret/profiles", auth=AUTH)

    assert response.status_code == 200
    assert response.json()["warnings"] == [
        (
            "домен www.reddit.com есть в alpha.txt и beta.txt — обработает "
            "профиль alpha (идёт первым по имени)"
        )
    ]


class FakeProbeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


def install_fake_probe_httpx(module, monkeypatch, status_code=200):
    """Подменяет httpx.Client: запоминает аргументы конструктора и запросы."""
    calls = {"client": [], "get": []}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            calls["client"].append({"args": args, "kwargs": kwargs})

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            calls["get"].append((url, kwargs))
            return FakeProbeResponse(status_code)

    monkeypatch.setattr(module.httpx, "Client", FakeClient)
    return calls


def test_probe_reddit_direct(panel, monkeypatch):
    calls = install_fake_probe_httpx(panel.module, monkeypatch, status_code=200)

    result = panel.module.probe_reddit_direct()

    assert result["ok"] is True
    assert "HTTP 200" in result["detail"]
    assert "mihomo→direct+zapret" in result["detail"]
    assert calls["client"] == [
        {"args": (), "kwargs": {"proxy": "http://127.0.0.1:7890", "timeout": 10}}
    ]
    assert calls["get"] == [("https://www.reddit.com/", {"follow_redirects": False})]
    assert panel.module.PROBES["reddit_direct"] is panel.module.probe_reddit_direct


def test_probe_youtube_direct(panel, monkeypatch):
    calls = install_fake_probe_httpx(panel.module, monkeypatch, status_code=204)

    result = panel.module.probe_youtube_direct()

    assert result["ok"] is True
    assert "HTTP 204" in result["detail"]
    assert "mihomo→direct+zapret" in result["detail"]
    assert calls["client"] == [
        {"args": (), "kwargs": {"proxy": "http://127.0.0.1:7890", "timeout": 10}}
    ]
    assert calls["get"] == [
        ("https://www.youtube.com/generate_204", {"follow_redirects": False})
    ]
    assert panel.module.PROBES["youtube_direct"] is panel.module.probe_youtube_direct


def test_probe_worker_without_socks_uses_direct_path(panel, monkeypatch):
    monkeypatch.setitem(panel.module.ENV, "BASE_DOMAIN", "worker.example")
    monkeypatch.setitem(panel.module.ENV, "SOCKS_URL", "")
    calls = install_fake_probe_httpx(panel.module, monkeypatch, status_code=200)

    result = panel.module.probe_worker()

    assert result["ok"] is True
    assert result["detail"] == "HTTP 200 от https://worker.example/"
    assert "через SOCKS" not in result["detail"]
    assert calls["client"] == [{"args": (), "kwargs": {"proxy": None, "timeout": 8}}]
    assert calls["get"] == [("https://worker.example/", {"follow_redirects": False})]
    assert panel.module.PROBES["cf_worker"] is panel.module.probe_worker


def test_probe_worker_with_socks_goes_through_exit_proxy(panel, monkeypatch):
    # 426 от Worker — нормальный ответ живого сервиса: это не ошибка пробы.
    monkeypatch.setitem(panel.module.ENV, "BASE_DOMAIN", "worker.example")
    monkeypatch.setitem(
        panel.module.ENV, "SOCKS_URL", "socks://demo:demo@proxy.invalid:1080"
    )
    calls = install_fake_probe_httpx(panel.module, monkeypatch, status_code=426)

    result = panel.module.probe_worker()

    assert result["ok"] is True
    assert result["detail"] == "HTTP 426 от https://worker.example/ (через SOCKS)"
    assert calls["client"] == [
        {
            "args": (),
            "kwargs": {
                "proxy": "socks5h://demo:demo@proxy.invalid:1080",
                "timeout": 8,
            },
        }
    ]
    assert calls["get"] == [("https://worker.example/", {"follow_redirects": False})]


def test_static_has_dpi_split_and_strategy_controls(panel):
    html = panel.client.get("/", auth=AUTH).text
    js = panel.client.get("/static/app.js", auth=AUTH).text

    assert 'data-list="dpi-split"' in html
    assert 'id="strategy-card"' in html
    assert 'id="strategy-desync"' in html
    assert 'id="strategy-extra"' in html
    assert "'dpi-split'" in js
    assert "reddit_direct" in js
    assert "zapretProfiles" in js


# ---------------- DNS шлюза ----------------

def test_dns_get_defaults(panel):
    response = panel.client.get("/api/dns", auth=AUTH)
    assert response.status_code == 200
    assert response.json() == {"primary": "9.9.9.9", "secondary": ""}


def test_dns_get_reads_fresh_env_and_strips(panel):
    write_env(
        panel.etc,
        ENV_CONTENT + "DNS_PRIMARY=' 1.1.1.1 '\nDNS_SECONDARY=' 1.0.0.1 '\n",
    )
    response = panel.client.get("/api/dns", auth=AUTH)
    assert response.status_code == 200
    assert response.json() == {"primary": "1.1.1.1", "secondary": "1.0.0.1"}


def test_dns_get_empty_secondary_and_missing_primary(panel):
    write_env(panel.etc, ENV_CONTENT + "DNS_SECONDARY='8.8.4.4'\n")
    response = panel.client.get("/api/dns", auth=AUTH)
    assert response.status_code == 200
    assert response.json() == {"primary": "9.9.9.9", "secondary": "8.8.4.4"}


def test_dns_put_valid_primary_and_secondary(panel):
    response = panel.client.put(
        "/api/dns",
        json={"primary": "1.1.1.1", "secondary": "1.0.0.1"},
        auth=AUTH,
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "ok": True,
        "primary": "1.1.1.1",
        "secondary": "1.0.0.1",
    }
    assert panel.calls == [
        [
            "sudo",
            "-n",
            panel.module.DNS_SET,
            "--primary",
            "1.1.1.1",
            "--secondary",
            "1.0.0.1",
        ]
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"primary": "9.9.9.9", "secondary": ""},
        {"primary": " 8.8.8.8 ", "secondary": "   "},
        {"primary": "8.8.8.8"},
    ],
)
def test_dns_put_empty_or_missing_secondary(panel, payload):
    response = panel.client.put("/api/dns", json=payload, auth=AUTH)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["secondary"] == ""
    call = next(item for item in panel.calls if panel.module.DNS_SET in item)
    assert call[:4] == ["sudo", "-n", panel.module.DNS_SET, "--primary"]
    assert call[5:] == ["--secondary", ""]


def test_dns_put_invalid_json_400(panel):
    response = panel.client.put("/api/dns", content=b"not json", auth=AUTH)
    assert response.status_code == 400
    assert "JSON" in response.json()["detail"]
    assert not any(panel.module.DNS_SET in call for call in panel.calls)


@pytest.mark.parametrize("body", [b"[]", b'"x"', b"null", b"42"])
def test_dns_put_non_object_400(panel, body):
    response = panel.client.put("/api/dns", content=body, auth=AUTH)
    assert response.status_code == 400
    assert not any(panel.module.DNS_SET in call for call in panel.calls)


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"secondary": "1.0.0.1"},
        {"primary": ""},
        {"primary": "   "},
        {"primary": 123},
        {"primary": None},
        {"primary": ["1.1.1.1"]},
        {"primary": "999.1.1.1"},
        {"primary": "1.2.3"},
        {"primary": "01.2.3.4"},
        {"primary": "::1"},
        {"primary": "dns.example.com"},
        {"primary": "9.9.9.9;id"},
        {"primary": "1.1.1.1", "secondary": 1},
        {"primary": "1.1.1.1", "secondary": None},
        {"primary": "1.1.1.1", "secondary": "bad"},
        {"primary": "1.1.1.1", "secondary": "::1"},
        {"primary": "1.1.1.1", "secondary": "999.1.1.1"},
        {"primary": "1.1.1.1", "secondary": "1.2.3"},
        {"primary": "1.1.1.1", "secondary": "1.1.1.01"},
    ],
)
def test_dns_put_rejects_invalid_payload(panel, payload):
    response = panel.client.put("/api/dns", json=payload, auth=AUTH)

    assert response.status_code == 400, response.text
    assert not any(panel.module.DNS_SET in call for call in panel.calls)


def test_dns_put_error_details_name_key(panel):
    response = panel.client.put(
        "/api/dns", json={"primary": "9.9.9.9;id"}, auth=AUTH
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "DNS_PRIMARY: ожидается IPv4-адрес"

    response = panel.client.put(
        "/api/dns",
        json={"primary": "1.1.1.1", "secondary": "dns.example.com"},
        auth=AUTH,
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "DNS_SECONDARY: ожидается IPv4-адрес"


def test_dns_put_body_limit_413(panel):
    response = panel.client.put(
        "/api/dns", content=b"{" + b" " * 1024 + b"}", auth=AUTH
    )
    assert response.status_code == 413
    assert response.json()["detail"] == "Тело запроса больше 1 КБ"
    assert not any(panel.module.DNS_SET in call for call in panel.calls)


def test_dns_put_chunked_body_limit_413(panel):
    def chunks():
        for _ in range(3):
            yield b"a" * 600

    response = panel.client.put("/api/dns", content=chunks(), auth=AUTH)
    assert response.status_code == 413
    assert response.json()["detail"] == "Тело запроса больше 1 КБ"
    assert not any(panel.module.DNS_SET in call for call in panel.calls)


def test_dns_put_helper_failure_502(etc, monkeypatch):
    def failing(args, timeout=60):
        if any("routeweave-dns-set.sh" in arg for arg in args):
            return subprocess.CompletedProcess(args, 1, "", "helper: bad dns")
        return default_handler(args, timeout)

    _module, client, _ = make_client(monkeypatch, handler=failing)
    response = client.put(
        "/api/dns", json={"primary": "1.1.1.1", "secondary": ""}, auth=AUTH
    )

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert "Не удалось применить DNS" in detail
    assert "helper: bad dns" in detail


def test_dns_status_config_and_cache_reset(etc, monkeypatch):
    def handler(args, timeout=60):
        if any("routeweave-dns-set.sh" in arg for arg in args):
            write_env(
                etc,
                ENV_CONTENT
                + "DNS_PRIMARY='1.1.1.1'\nDNS_SECONDARY='1.0.0.1'\n",
            )
            return subprocess.CompletedProcess(args, 0, "", "")
        return default_handler(args, timeout)

    _module, client, _ = make_client(monkeypatch, handler=handler)

    first = client.get("/api/status", auth=AUTH)
    assert first.status_code == 200
    cfg = first.json()["config"]
    assert cfg["dns_primary"] == "9.9.9.9"
    assert cfg["dns_secondary"] == ""

    put = client.put(
        "/api/dns",
        json={"primary": "1.1.1.1", "secondary": "1.0.0.1"},
        auth=AUTH,
    )
    assert put.status_code == 200, put.text

    second = client.get("/api/status", auth=AUTH)
    assert second.status_code == 200
    cfg2 = second.json()["config"]
    assert cfg2["dns_primary"] == "1.1.1.1"
    assert cfg2["dns_secondary"] == "1.0.0.1"


def test_dns_card_static_assets(panel):
    html = panel.client.get("/", auth=AUTH).text
    js = panel.client.get("/static/app.js", auth=AUTH).text

    for token in (
        'id="dns-card"',
        'id="dns-primary"',
        'id="dns-secondary"',
        'id="dns-save"',
        'id="dns-state"',
        'placeholder="9.9.9.9"',
        'placeholder="необязательно"',
        'inputmode="decimal"',
        'autocomplete="off"',
        'spellcheck="false"',
        'maxlength="15"',
        'aria-describedby="dns-state"',
        'role="status"',
        "Сохранить DNS",
    ):
        assert token in html, token
    assert html.index('id="dns-card"') < html.index("Zashboard")

    card = html[html.index('id="dns-card"') : html.index("Zashboard")]
    assert "required" in card
    assert "inline" not in card
    assert "onclick=" not in card
    assert "style=" not in card
    assert card.count("aria-describedby") >= 2

    for token in (
        "/api/dns",
        "API.dns",
        "loadDns",
        "saveDns",
        "dns_primary",
        "dns_secondary",
        "DNS шлюза",
    ):
        assert token in js, token
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert forbidden not in js
