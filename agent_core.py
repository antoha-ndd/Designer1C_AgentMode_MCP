# -*- coding: utf-8 -*-
"""Ядро управления конфигуратором 1С в агентском режиме (без EDT).

Проверено эмпирически на 1С 8.3.27.1859 / 8.5.1.1302 (Windows):
  * агент = SSH-сервер на 127.0.0.1:1543 (libssh 0.9.3, ssh-rsa);
  * обмен по stdin/stdout интерактивной оболочки, приглашение "designer> ";
  * выгруженные файлы попадают в <AgentBaseDir>/<N>/ (обычно /0/).

ВАЖНО (найдено эмпирически): CREATEINFOBASE требует путь БЕЗ кавычек:
    CREATEINFOBASE File=C:\\path\\ib      -> OK
    CREATEINFOBASE File="C:\\path\\ib"   -> "Неверные или отсутствующие параметры"
"""
from __future__ import annotations

import atexit
import glob
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any

PROMPT = "designer> "

# Кандидаты каталогов с платформой (Windows/Linux)
PLATFORM_ROOTS = [
    r"C:\Program Files\1cv8",
    r"C:\Program Files (x86)\1cv8",
    "/opt/1cv8",
    "/opt/1C/v8.3",
]

_LOGIN_MARKERS = ("имя:", "имя пользователя", "пользователь:", "user name",
                  "password:", "пароль:")
_LOGIN_NAME_MARKERS = ("имя пользователя", "имя:", "user name", "user:")
_PWD_MARKERS = ("пароль", "password")


class AgentError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
#  Обнаружение платформы
# --------------------------------------------------------------------------- #
def find_platform(version: str | None = None) -> str:
    """Возвращает полный путь к исполняемому файлу конфигуратора."""
    exe_name = "1cv8.exe" if os.name == "nt" else "1cv8"
    candidates: list[tuple[str, str]] = []
    for root in PLATFORM_ROOTS:
        if not os.path.isdir(root):
            continue
        for entry in os.listdir(root):
            full = os.path.join(root, entry)
            if not os.path.isdir(full):
                continue
            exe = os.path.join(full, "bin", exe_name)
            if os.path.isfile(exe):
                candidates.append((entry, exe))
    if not candidates:
        raise AgentError(
            "Платформа 1С не найдена. Укажите version или PLATFORM_ROOTS."
        )
    if version:
        for ver, exe in candidates:
            if ver == version:
                return exe
        raise AgentError(f"Версия {version} не найдена. Доступны: "
                         f"{[v for v, _ in candidates]}")
    candidates.sort(key=lambda kv: _ver_tuple(kv[0]), reverse=True)
    return candidates[0][1]


def _ver_tuple(v: str) -> tuple[int, ...]:
    out = []
    for part in v.split("."):
        try:
            out.append(int(part))
        except ValueError:
            out.append(0)
    return tuple(out)


# --------------------------------------------------------------------------- #
#  Разбор описания информационной базы
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class InfobaseSpec:
    """Унифицированное описание ИБ (файловая или серверная)."""
    kind: str          # "file" | "server"
    path: str = ""     # для file
    server: str = ""   # для server
    ref: str = ""      # для server
    raw: str = ""

    @property
    def key(self) -> str:
        if self.kind == "file":
            return "file:" + os.path.normcase(os.path.abspath(self.path))
        return f"server:{self.server.lower()}/{self.ref.lower()}"

    @property
    def conn_str(self) -> str:
        if self.kind == "file":
            return f'File="{self.path}";'
        return f'Srvr="{self.server}";Ref="{self.ref}";'

    def cli_arg(self) -> str:
        r"""Аргумент командной строки конфигуратора.

        ПРОВЕРЕНО ЭМПИРИЧЕСКИ (8.5.1.1302):
        кавычки ЛОМАЮТ разбор, и клиент падает на порт-заглушку 1542
        («Сервер 1С:Предприятия не обнаружен»). Работает только
        БЕЗ кавычек, разделитель — ОБРАТНЫЙ СЛЭШ:
            /SMyServer\MyBase        -> OK
            /S"MyServer"/"MyBase"    -> FAIL
            /S"MyServer\MyBase"      -> FAIL
        """
        if self.kind == "file":
            return f"/F{self.path}"
        return f"/S{self.server}\\{self.ref}"

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "path": self.path,
                "server": self.server, "ref": self.ref,
                "conn_str": self.conn_str}


_RE_SRVR = None
_RE_REF = None


def parse_infobase(spec: str | dict[str, Any]) -> InfobaseSpec:
    """Понимает: путь к каталогу, 'File=...', строку 'Srvr="..";Ref="..";',
    'server/base', либо dict {'server': ..., 'ref': ...}."""
    if isinstance(spec, dict):
        server = str(spec.get("server") or spec.get("Srvr") or "").strip()
        ref = str(spec.get("ref") or spec.get("Ref") or "").strip()
        if not server or not ref:
            raise AgentError("Для серверной ИБ нужны server и ref")
        return InfobaseSpec(kind="server", server=server, ref=ref,
                            raw=f'{server}/{ref}')

    text = str(spec).strip()
    if not text:
        raise AgentError("Пустое описание информационной базы")

    low = text.lower()
    # Серверная: Srvr="host";Ref="base";
    if "srvr=" in low or "ref=" in low:
        server = _extract(text, "Srvr")
        ref = _extract(text, "Ref")
        if not server or not ref:
            raise AgentError(
                f"Не удалось разобрать строку соединения: {text!r}")
        return InfobaseSpec(kind="server", server=server, ref=ref, raw=text)

    # Файловая: File="path";
    if low.startswith("file="):
        path = text[5:].strip().strip('"').rstrip(";").strip('"')
        return InfobaseSpec(kind="file",
                            path=os.path.abspath(path), raw=text)

    # host/base без кавычек
    if "/" in text and not os.path.isdir(text) and not _looks_like_path(text):
        host, _, ref = text.partition("/")
        return InfobaseSpec(kind="server", server=host.strip(),
                            ref=ref.strip(), raw=text)

    # Иначе — путь к файловой ИБ
    return InfobaseSpec(kind="file", path=os.path.abspath(text), raw=text)


def _extract(text: str, param: str) -> str:
    import re
    m = re.search(rf'{param}\s*=\s*"([^"]*)"', text, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m = re.search(rf'{param}\s*=\s*([^;]+)', text, re.IGNORECASE)
    return m.group(1).strip().strip('"') if m else ""


def _looks_like_path(text: str) -> bool:
    return (":" in text[:3] or text.startswith(("/", "\\", ".")))


def list_platforms() -> list[str]:
    found = []
    exe_name = "1cv8.exe" if os.name == "nt" else "1cv8"
    for root in PLATFORM_ROOTS:
        if not os.path.isdir(root):
            continue
        for entry in os.listdir(root):
            if os.path.isfile(os.path.join(root, entry, "bin", exe_name)):
                found.append(entry)
    return sorted(found, key=_ver_tuple, reverse=True)


# --------------------------------------------------------------------------- #
#  Информационная база
# --------------------------------------------------------------------------- #
def create_infobase(ib_dir: str, exe: str | None = None,
                    locale: str | None = None) -> dict[str, Any]:
    """Создаёт файловую ИБ. Путь передаётся БЕЗ кавычек (иначе ошибка)."""
    exe = exe or find_platform()
    ib_dir = os.path.abspath(ib_dir)
    os.makedirs(os.path.dirname(ib_dir) or ".", exist_ok=True)
    log = os.path.join(tempfile.gettempdir(), f"1c_create_{int(time.time())}.log")
    argv = [exe, "CREATEINFOBASE", f"File={ib_dir}"]
    if locale:
        argv.append(f"Locale={locale}")
    argv += ["/DisableStartupDialogs", "/DisableStartupMessages", "/Out", log]
    proc = subprocess.run(argv, capture_output=True, timeout=600)
    message = _read_1c_log(log)
    _safe_unlink(log)
    ok = proc.returncode == 0 and os.path.isdir(ib_dir)
    return {"ok": ok, "path": ib_dir, "exit": proc.returncode,
            "message": message}


# Пользователь ИБ для агентского режима (логин вводится в SSH-сессии,
# т.к. /N и /P в режиме агента платформа игнорирует).
# Задаются переменными окружения или передаются в инструменты MCP.
DEFAULT_USER = os.environ.get("1C_AGENT_USER", "")
DEFAULT_PASSWORD = os.environ.get("1C_AGENT_PASSWORD", "")

# Хост кластера 1С для read-only диагностики (cluster_diagnose).
DEFAULT_SERVER = os.environ.get("1C_AGENT_SERVER", "localhost")

# ИБ по умолчанию — только из переменной окружения 1C_AGENT_INFOBASE.
# Никакие адреса и имена баз в код не зашиваются.
DEFAULT_INFOBASE: dict[str, Any] | None = None
_env_infobase = os.environ.get("1C_AGENT_INFOBASE", "").strip()
if _env_infobase:
    DEFAULT_INFOBASE = parse_infobase(_env_infobase).describe()


def resolve_infobase(infobase: str | dict[str, Any] | None = None
                     ) -> str | dict[str, Any]:
    """Возвращает ИБ из аргумента либо из переменной окружения.

    Если ИБ нигде не указана — ошибка с подсказкой по настройке.
    """
    if infobase:
        return infobase
    if DEFAULT_INFOBASE:
        return DEFAULT_INFOBASE
    raise AgentError(
        "Информационная база не указана: передайте параметр infobase "
        "или задайте переменную окружения 1C_AGENT_INFOBASE "
        "(формат: 'server/base' для серверной ИБ или путь для файловой).")


def session_required_infobase() -> dict[str, Any]:
    """ИБ по умолчанию: значение 1C_AGENT_INFOBASE либо исключение."""
    return dict(resolve_infobase())


# --------------------------------------------------------------------------- #
#  Диагностика кластера 1С
# --------------------------------------------------------------------------- #
def _tcp_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _listening_ports() -> dict[int, int]:
    """Порт -> PID для прослушиваемых TCP-портов (Windows: netstat)."""
    result: dict[int, int] = {}
    try:
        from subprocess import run
        out = run(["netstat", "-ano"], capture_output=True, text=True,
                  timeout=30).stdout
    except Exception:
        return result
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" \
                and parts[3].upper() == "LISTENING":
            local = parts[1]
            port_txt = local.rsplit(":", 1)[-1]
            if port_txt.isdigit():
                try:
                    result[int(port_txt)] = int(parts[4])
                except ValueError:
                    pass
    return result


def diagnose_cluster(server: str = DEFAULT_SERVER) -> dict[str, Any]:
    """Read-only диагностика кластера 1С.

    Ловит типовой блокер: rmngr выдаёт клиентам порт rphost (1542),
    а рабочие процессы слушают другой диапазон -> база недоступна
    ни в каком режиме, а агент висит на SSH-аутентификации.
    """
    ports = _listening_ports()
    standard = {1540: "ragent", 1541: "rmngr (главный менеджер)",
                1545: "ras", 1542: "rphost (по умолчанию)"}
    seen = {}
    for port, role in standard.items():
        seen[f"{port} ({role})"] = {
            "listening": port in ports,
            "pid": ports.get(port),
        }
    rphost_like = sorted(p for p in ports if 1500 <= p <= 1699
                         and p not in (1540, 1541, 1545))
    problems: list[str] = []
    if 1541 not in ports:
        problems.append(
            "Порт 1541 (менеджер кластера) не слушается — сервер 1С не запущен "
            "или служба агента остановлена.")
    if 1542 not in ports and rphost_like:
        problems.append(
            f"Порт 1542 НЕ слушается, но рабочие процессы слушают "
            f"{rphost_like}. Клиент получает от rmngr неверный порт -> "
            f"«Сервер 1С:Предприятия не обнаружен». Нужен перезапуск "
            f"рабочих процессов/службы сервера 1С.")
    return {
        "server": server,
        "ports": seen,
        "rphost_ports": rphost_like,
        "tcp_1541": _tcp_open(server, 1541),
        "tcp_1542": _tcp_open(server, 1542),
        "problems": problems,
        "ok": not problems,
    }


def _read_1c_log(path: str) -> str:
    if not os.path.isfile(path):
        return ""
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "utf-16", "cp1251"):
        try:
            return raw.decode(enc).strip()
        except Exception:
            continue
    return raw[:400].decode("latin-1", "replace")


def _safe_unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
#  Один агент = одна информационная база
# --------------------------------------------------------------------------- #
@dataclass
class AgentProcess:
    infobase: str
    exe: str
    port: int = 1543
    agent_base_dir: str = ""
    listen_address: str = "127.0.0.1"
    visible: bool = False
    extra_args: list[str] = field(default_factory=list)

    proc: subprocess.Popen | None = None
    _spec: InfobaseSpec | None = None
    _client: Any = None
    _channel: Any = None
    _log_path: str = ""
    _lock: threading.RLock = field(default_factory=threading.RLock)
    connected_ib: bool = False
    user: str = ""
    password: str = ""

    def __post_init__(self) -> None:
        self._spec = parse_infobase(self.infobase)

    @property
    def spec(self) -> InfobaseSpec:
        assert self._spec is not None
        return self._spec

    # -- жизненный цикл ---------------------------------------------------- #
    def start(self, timeout: float = 120.0) -> dict[str, Any]:
        with self._lock:
            if self.proc and self.proc.poll() is None:
                return self.status()
            if not self.agent_base_dir:
                self.agent_base_dir = tempfile.mkdtemp(prefix="1c_agent_base_")
            os.makedirs(self.agent_base_dir, exist_ok=True)
            self._log_path = os.path.join(
                self.agent_base_dir, f"agent_{int(time.time())}.log")

            argv = [self.exe, "DESIGNER", self.spec.cli_arg(),
                    "/AgentMode", "/AgentPort", str(self.port),
                    "/AgentListenAddress", self.listen_address,
                    "/AgentSSHHostKeyAuto",
                    "/AgentBaseDir", self.agent_base_dir,
                    "/Out", self._log_path]
            if self.visible:
                argv.append("/Visible")
            argv.extend(self.extra_args)

            logf = open(self._log_path + ".stdout", "wb")
            self.proc = subprocess.Popen(
                argv, stdout=logf, stderr=subprocess.STDOUT,
                cwd=self.agent_base_dir)
            if not _wait_port(self.listen_address, self.port, timeout):
                self._kill()
                detail = _read_1c_log(self._log_path)
                raise AgentError(
                    f"Агент не открыл порт {self.port} за {timeout} c."
                    f" ИБ: {self.spec.conn_str}. Лог: {detail or self._log_path}")
            return self.status()

    def _kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=10)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self._close_ssh()

    def stop(self, graceful: bool = True) -> dict[str, Any]:
        with self._lock:
            message = ""
            if graceful:
                try:
                    message = self.run("common shutdown", timeout=15)
                except Exception as exc:  # noqa: BLE001
                    message = f"graceful shutdown failed: {exc}"
            self._close_ssh()
            self._kill()
            return {"stopped": True, "message": message.strip()}

    def _close_ssh(self) -> None:
        for closer in (self._channel, self._client):
            try:
                if closer:
                    closer.close()
            except Exception:
                pass
        self._channel = None
        self._client = None
        self.connected_ib = False

    def status(self) -> dict[str, Any]:
        alive = bool(self.proc and self.proc.poll() is None)
        return {
            "infobase": self.infobase,
            **self.spec.describe(),
            "exe": self.exe,
            "port": self.port,
            "pid": self.proc.pid if alive else None,
            "alive": alive,
            "ssh_connected": self._channel is not None,
            "connected_ib": self.connected_ib,
            "agent_base_dir": self.agent_base_dir,
            "log": self._log_path,
        }

    # -- SSH ---------------------------------------------------------------- #
    def _ensure_ssh(self) -> None:
        """Подключается к агенту по SSH.

        ВАЖНО: агент аутентифицирует клиента учётными данными ПОЛЬЗОВАТЕЛЯ ИБ,
        а не ОС. Поэтому логин/пароль ИБ нужны уже на этапе SSH-connect —
        /N и /P в командной строке агентского режима игнорируются.
        """
        if self._channel is not None:
            return
        import paramiko

        user = self.user or DEFAULT_USER
        password = self.password or DEFAULT_PASSWORD

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(
                hostname=self.listen_address, port=self.port,
                username=user, password=password,
                allow_agent=False, look_for_keys=False,
                timeout=60, auth_timeout=60, banner_timeout=30)
        except Exception as exc:  # noqa: BLE001
            try:
                client.close()
            except Exception:
                pass
            raise AgentError(
                f"SSH-аутентификация не удалась для пользователя ИБ "
                f"{user!r}: {exc}") from exc

        self._client = client
        chan = client.get_transport().open_session()
        chan.invoke_shell()
        self._channel = chan
        time.sleep(0.4)
        self._drain(timeout=30.0)  # баннер

    def _drain(self, timeout: float = 600.0, quiet: float = 0.35) -> str:
        chan = self._channel
        buf = ""
        start = last = time.time()
        while True:
            if chan.recv_ready():
                buf += chan.recv(65536).decode("utf-8", "replace")
                last = time.time()
                continue
            if buf.rstrip().endswith(PROMPT.rstrip()) and (time.time() - last) > quiet:
                break
            if time.time() - start > timeout:
                raise AgentError(
                    f"Таймаут ожидания ответа агента ({timeout} c)."
                    f" Получено: {buf[-800:]!r}")
            if chan.exit_status_ready() and not chan.recv_ready():
                break
            time.sleep(0.05)
        return buf

    def run(self, command: str, timeout: float = 600.0) -> str:
        """Выполняет одну команду агента и возвращает её вывод."""
        with self._lock:
            self._ensure_ssh()
            while self._channel.recv_ready():
                self._channel.recv(65536)
            self._channel.send(command + "\n")
            raw = self._drain(timeout=timeout)
            return _strip_echo(raw, command)

    def run_checked(self, command: str, timeout: float = 600.0) -> dict[str, Any]:
        """Выполняет команду и классифицирует результат (успех/ошибка)."""
        out = self.run(command, timeout=timeout)
        low = out.lower()
        failed = ("ошибка" in low or "error" in low
                  or "не удалось" in low or "failed" in low)
        return {"command": command, "ok": not failed, "output": out}

    # -- высокоуровневые операции ------------------------------------------ #
    def connect_ib(self, user: str = "", password: str = "",
                   timeout: float = 300.0) -> str:
        """Подключение к ИБ внутри агентской SSH-сессии.

        Учётные данные уже переданы при SSH-connect (агент аутентифицирует
        ими). Если платформа дополнительно запросит логин/пароль —
        отправляем их в ответ на приглашение.
        """
        with self._lock:
            if user:
                self.user = user
            if password:
                self.password = password
            self._ensure_ssh()
            while self._channel.recv_ready():
                self._channel.recv(65536)
            self._channel.send("common connect-ib\n")
            out = ""
            for _ in range(6):
                out += self._drain(timeout=timeout, quiet=0.8)
                low = out.lower()
                if any(m in low for m in _PWD_MARKERS):
                    self._channel.send((self.password or "") + "\n")
                    continue
                if any(m in low for m in _LOGIN_NAME_MARKERS):
                    self._channel.send((self.user or "") + "\n")
                    continue
                break
            ok = not any(x in out.lower() for x in
                         ("ошибка", "не идентифицирован", "error"))
            self.connected_ib = ok
            return _strip_echo(out, "common connect-ib")

    def disconnect_ib(self) -> str:
        out = self.run("common disconnect-ib", timeout=120)
        self.connected_ib = False
        return out

    # -- файлы -------------------------------------------------------------- #
    def resolve_output(self, name: str) -> str | None:
        """Ищет файл, созданный агентом внутри AgentBaseDir."""
        pattern = os.path.join(self.agent_base_dir, "**", name)
        matches = glob.glob(pattern, recursive=True)
        if not matches:
            return None
        matches.sort(key=os.path.getmtime, reverse=True)
        return matches[0]

    def list_files(self) -> list[dict[str, Any]]:
        out = []
        for path in glob.glob(os.path.join(self.agent_base_dir, "**", "*"),
                              recursive=True):
            if os.path.isfile(path):
                out.append({"path": path,
                            "size": os.path.getsize(path),
                            "mtime": os.path.getmtime(path)})
        out.sort(key=lambda r: r["mtime"], reverse=True)
        return out


def _strip_echo(raw: str, command: str) -> str:
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    # убрать эхо самой команды
    if text.startswith(command):
        text = text[len(command):]
    text = text.strip("\n")
    # отрезать приглашение (учитывая возможный хвостовой пробел)
    marker = PROMPT.strip()
    stripped = text.rstrip()
    if stripped.endswith(marker):
        text = stripped[: -len(marker)]
    elif stripped == marker:
        text = ""
    return text.strip("\n")


def _wait_port(host: str, port: int, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            time.sleep(0.3)
    return False


# --------------------------------------------------------------------------- #
#  Менеджер (реестр агентов)
# --------------------------------------------------------------------------- #
class AgentManager:
    def __init__(self) -> None:
        self._agents: dict[str, AgentProcess] = {}
        self._lock = threading.RLock()
        atexit.register(self.shutdown_all)

    @staticmethod
    def _key(infobase: str | dict[str, Any]) -> str:
        return parse_infobase(infobase).key

    def start(self, infobase: str | dict[str, Any] = "", version: str | None = None,
              port: int | None = None, agent_base_dir: str | None = None,
              visible: bool = False, user: str = "",
              password: str = "") -> dict[str, Any]:
        infobase = resolve_infobase(infobase)
        key = self._key(infobase)
        with self._lock:
            existing = self._agents.get(key)
            if existing and existing.status()["alive"]:
                return existing.status()
            exe = find_platform(version)
            chosen = port or self._free_port(1543)
            spec = parse_infobase(infobase)
            agent = AgentProcess(
                infobase=spec.raw or str(infobase), exe=exe, port=chosen,
                agent_base_dir=agent_base_dir or "", visible=visible,
                user=user or DEFAULT_USER,
                password=password or DEFAULT_PASSWORD)
            agent.start()
            self._agents[key] = agent
            return agent.status()

    def get(self, infobase: str | dict[str, Any] = "") -> AgentProcess:
        infobase = resolve_infobase(infobase)
        key = self._key(infobase)
        with self._lock:
            agent = self._agents.get(key)
        if not agent:
            raise AgentError(
                f"Агент для ИБ {infobase} не запущен. Сначала agent_start.")
        return agent

    def stop(self, infobase: str | dict[str, Any] = "",
             graceful: bool = True) -> dict[str, Any]:
        infobase = resolve_infobase(infobase)
        key = self._key(infobase)
        with self._lock:
            agent = self._agents.pop(key, None)
        if not agent:
            return {"stopped": False, "message": "агент не запущен"}
        return agent.stop(graceful=graceful)

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [a.status() for a in self._agents.values()]

    def shutdown_all(self) -> None:
        with self._lock:
            agents = list(self._agents.values())
            self._agents.clear()
        for agent in agents:
            try:
                agent.stop(graceful=False)
            except Exception:
                pass

    @staticmethod
    def _free_port(start: int) -> int:
        for port in range(start, start + 200):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    continue
        raise AgentError("Не удалось найти свободный порт")


MANAGER = AgentManager()
