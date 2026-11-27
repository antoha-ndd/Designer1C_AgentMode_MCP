# -*- coding: utf-8 -*-
"""MCP-сервер для работы с конфигуратором 1С:Предприятие в агентском режиме.

Работает БЕЗ 1С:EDT: конфигуратор запускается с ключом /AgentMode и
превращается в SSH-сервер, с которым этот сервер общается по протоколу SSH.

Запуск (stdio):
    python server.py

Регистрация в .mcp.json (пример — .mcp.json.example в корне репозитория):
    {
      "mcpServers": {
        "1c-agent": {
          "type": "stdio",
          "command": "python",
          "args": ["server.py"],
          "env": {
            "PYTHONIOENCODING": "utf-8",
            "1C_AGENT_INFOBASE": "MyServer/MyBase"
          }
        }
      }
    }

Учётные данные ИБ (пользователь/пароль) задаются переменными окружения
1C_AGENT_USER / 1C_AGENT_PASSWORD либо передаются в инструменты MCP —
в командную строку агентского режима они НЕ передаются (/N и /P игнорируются).
"""
from __future__ import annotations

import os
import sys
from typing import Any

# --- надёжная загрузка mcp с понятной диагностикой ------------------------- #
try:
    from mcp.server.fastmcp import FastMCP
except ImportError as exc:  # pragma: no cover
    sys.stderr.write(
        "Не найден пакет 'mcp'. Установите: pip install mcp\n"
        f"Детали: {exc}\n")
    raise

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from agent_core import (  # noqa: E402
    DEFAULT_SERVER,
    MANAGER,
    AgentError,
    create_infobase,
    diagnose_cluster,
    find_platform,
    list_platforms,
    resolve_infobase,
)

mcp = FastMCP("1c-designer-agent")


# --------------------------------------------------------------------- #
#  Диагностика окружения
# --------------------------------------------------------------------- #
@mcp.tool()
def agent_env_info() -> dict[str, Any]:
    """Показывает доступные версии платформы 1С и окружение.

    Вызывайте первым, чтобы понять, какая версия будет использована
    и какие агенты уже запущены.
    """
    try:
        versions = list_platforms()
        selected = find_platform() if versions else None
    except AgentError as exc:
        versions, selected = [], None
        return {"platforms": [], "selected": None,
                "error": str(exc), "agents": MANAGER.list()}
    return {
        "platforms": versions,
        "selected": selected,
        "python": sys.version.split()[0],
        "agents": MANAGER.list(),
    }


# --------------------------------------------------------------------- #
#  Информационная база
# --------------------------------------------------------------------- #
@mcp.tool()
def infobase_create(path: str, version: str | None = None,
                    locale: str | None = None) -> dict[str, Any]:
    """Создаёт новую файловую информационную базу 1С.

    Args:
        path: Каталог будущей ИБ, например D:/Bases/Test.
        version: Версия платформы (например "8.3.27.1859").
            Если не указана — берётся самая новая установленная.
        locale: Локаль, например "ru_RU". Обычно можно не указывать.

    Returns:
        Результат создания с сообщением платформы.
    """
    exe = find_platform(version) if version else None
    return create_infobase(path, exe=exe, locale=locale)


# --------------------------------------------------------------------- #
#  Управление агентом
# --------------------------------------------------------------------- #
@mcp.tool()
def agent_start(version: str | None = None,
                  port: int | None = None,
                  agent_base_dir: str | None = None,
                  visible: bool = False,
                  infobase: str = "") -> dict[str, Any]:
    """Запускает конфигуратор в агентском режиме (SSH-сервер) для одной ИБ.

    Один агент = одна информационная база. Для нескольких баз запускайте
    несколько агентов (порты подбираются автоматически).

    Args:
        infobase: Путь к файловой ИБ (например 'D:/Bases/Test') или
            серверная ИБ в формате 'server/base' (например 'MyServer/MyBase')
            либо строка соединения 'Srvr="server";Ref="base";'.
            Если не указана — берётся 1C_AGENT_INFOBASE.
        version: Версия платформы; по умолчанию — самая новая.
        port: TCP-порт агента; по умолчанию свободный начиная с 1543.
        agent_base_dir: Рабочий каталог агента (SFTP и выгрузки).
            По умолчанию — временный каталог.
        visible: Добавить /Visible (окно для выхода из агентского режима).

    Returns:
        Статус агента: порт, PID, каталог, состояние.
    """
    try:
        status = MANAGER.start(infobase, version=version, port=port,
                               agent_base_dir=agent_base_dir,
                               visible=visible)
        return {"ok": True, **status}
    except AgentError as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def agent_status(infobase: str = "") -> dict[str, Any]:
    """Возвращает статус агента для указанной информационной базы.

    Args:
        infobase: Путь к ИБ, для которой запускался агент.
    """
    try:
        return {"ok": True, **MANAGER.get(infobase).status()}
    except AgentError as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def agent_list() -> dict[str, Any]:
    """Перечисляет все запущенные этим сервером агенты."""
    return {"agents": MANAGER.list()}


@mcp.tool()
def agent_stop(graceful: bool = True,
                  infobase: str = "") -> dict[str, Any]:
    """Останавливает агент.

    Args:
        infobase: Путь к ИБ.
        graceful: True — сначала команда 'common shutdown', затем kill.
    """
    return MANAGER.stop(infobase, graceful=graceful)


# --------------------------------------------------------------------- #
#  Команды агента
# --------------------------------------------------------------------- #
@mcp.tool()
def agent_command(command: str,
                  timeout: float = 600.0,
                  infobase: str = "") -> dict[str, Any]:
    """Выполняет произвольную команду агента.

    Используйте для любого действия, не покрытого отдельными инструментами,
    например: 'help', 'options list', 'config generation-id',
    'config extensions properties get --all-extensions'.

    Args:
        infobase: Путь к ИБ.
        command: Текст команды (без приглашения), например
            'config dump-cfg --file=a.cf'.
        timeout: Таймаут ожидания ответа, секунды.

    Returns:
        ok, вывод команды и признак ошибки.
    """
    try:
        agent = MANAGER.get(infobase)
        return {"ok": True, **agent.run_checked(command, timeout=timeout)}
    except AgentError as exc:
        return {"ok": False, "error": str(exc)}


# --------------------------------------------------------------------- #
#  Подключение к ИБ
# --------------------------------------------------------------------- #
@mcp.tool()
def infobase_connect(user: str = "",
                  password: str = "",
                  infobase: str = "") -> dict[str, Any]:
    """Подключается к информационной базе (аналог 'common connect-ib').

    Пароль НЕ выводится в ответе. Для базы без пароля оставьте поля пустыми.

    Args:
        infobase: Путь к ИБ.
        user: Имя пользователя ИБ.
        password: Пароль пользователя ИБ.
    """
    try:
        agent = MANAGER.get(infobase)
        out = agent.connect_ib(user=user, password=password)
        return {"ok": "ошибка" not in out.lower(), "output": out}
    except AgentError as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def infobase_disconnect(infobase: str = "") -> dict[str, Any]:
    """Отключается от информационной базы ('common disconnect-ib').

    Args:
        infobase: Путь к ИБ.
    """
    try:
        agent = MANAGER.get(infobase)
        out = agent.disconnect_ib()
        return {"ok": "ошибка" not in out.lower(), "output": out}
    except AgentError as exc:
        return {"ok": False, "error": str(exc)}


# --------------------------------------------------------------------- #
#  Конфигурация
# --------------------------------------------------------------------- #
@mcp.tool()
def config_dump_to_file(file_name: str = "config.cf",
                  extension: str | None = None,
                  timeout: float = 900.0,
                  infobase: str = "") -> dict[str, Any]:
    """Выгружает конфигурацию (или расширение) в файл .cf/.cfe.

    Файл создаётся внутри рабочего каталога агента; путь возвращается.

    Args:
        infobase: Путь к ИБ.
        file_name: Имя итогового файла, например 'config.cf'.
        extension: Имя расширения (если выгружается расширение).
        timeout: Таймаут, секунды.
    """
    cmd = f"config dump-cfg --file={file_name}"
    if extension:
        cmd += f" --extension={extension}"
    return _file_producing(infobase, cmd, file_name, timeout)


@mcp.tool()
def config_dump_to_xml(dir_name: str = "src",
                  extension: str | None = None,
                  all_extensions: bool = False,
                  update: bool = False,
                  fmt: str = "hierarchical",
                  timeout: float = 1800.0,
                  infobase: str = "") -> dict[str, Any]:
    """Выгружает конфигурацию в XML-файлы (DumpConfigToFiles).

    Args:
        infobase: Путь к ИБ.
        dir_name: Каталог выгрузки внутри рабочего каталога агента.
        extension: Имя расширения.
        all_extensions: Выгрузить все расширения.
        update: Обновить существующую выгрузку (только изменённое).
        fmt: 'hierarchical' или 'plain'.
        timeout: Таймаут, секунды.
    """
    cmd = f"config dump-config-to-files --dir={dir_name} --format={fmt}"
    if extension:
        cmd += f" --extension={extension}"
    if all_extensions:
        cmd += " --all-extensions"
    if update:
        cmd += " --update"
    return _file_producing(infobase, cmd, "Configuration.xml", timeout,
                           subdir=dir_name)


@mcp.tool()
def config_load_from_file(file_name: str,
                  extension: str | None = None,
                  timeout: float = 1200.0,
                  infobase: str = "") -> dict[str, Any]:
    """Загружает конфигурацию/расширение из файла .cf/.cfe (LoadCfg).

    Args:
        infobase: Путь к ИБ.
        file_name: Имя файла в рабочем каталоге агента (можно предварительно
            положить туда через agent_base_dir).
        extension: Имя расширения.
        timeout: Таймаут, секунды.
    """
    cmd = f"config load-cfg --file={file_name}"
    if extension:
        cmd += f" --extension={extension}"
    return _run(infobase, cmd, timeout)


@mcp.tool()
def config_load_from_xml(dir_name: str = "src",
                  extension: str | None = None,
                  all_extensions: bool = False,
                  fmt: str = "hierarchical",
                  partial: bool = False,
                  update_dump_info: bool = False,
                  timeout: float = 1800.0,
                  infobase: str = "") -> dict[str, Any]:
    """Загружает конфигурацию из XML-файлов (LoadConfigFromFiles).

    Args:
        infobase: Путь к ИБ.
        dir_name: Каталог с XML внутри рабочего каталога агента.
        extension: Имя расширения.
        all_extensions: Загрузить все расширения.
        fmt: 'hierarchical' или 'plain'.
        partial: Частичная загрузка (--partial).
        update_dump_info: Пересоздать ConfigDumpInfo.xml.
        timeout: Таймаут, секунды.
    """
    cmd = f"config load-config-from-files --dir={dir_name} --format={fmt}"
    if extension:
        cmd += f" --extension={extension}"
    if all_extensions:
        cmd += " --all-extensions"
    if partial:
        cmd += " --partial"
    if update_dump_info:
        cmd += " --update-config-dump-info"
    return _run(infobase, cmd, timeout)


@mcp.tool()
def config_update_db(dynamic: bool = True,
                  server: bool = True,
                  extension: str | None = None,
                  session_terminate: str = "force",
                  warnings_as_errors: bool = False,
                  timeout: float = 3600.0,
                  infobase: str = "") -> dict[str, Any]:
    """Обновляет конфигурацию базы данных (UpdateDBCfg).

    ВНИМАНИЕ: изменяет ИБ. Реструктуризация может требовать
    исключительной блокировки.

    Args:
        infobase: Путь к ИБ.
        dynamic: Пытаться динамическое обновление (--dynamic-enable).
        server: Выполнять на стороне сервера 1С (--server).
        extension: Имя расширения.
        session_terminate: 'disable' | 'prompt' | 'force'.
        warnings_as_errors: Считать предупреждения ошибками.
        timeout: Таймаут, секунды.
    """
    cmd = "config update-db-cfg"
    cmd += " --dynamic-enable" if dynamic else " --dynamic-disable"
    if server:
        cmd += " --server"
    if extension:
        cmd += f" --extension={extension}"
    if session_terminate:
        cmd += f" --session-terminate={session_terminate}"
    if warnings_as_errors:
        cmd += " --warnings-as-errors"
    return _run(infobase, cmd, timeout)


@mcp.tool()
def config_dump_ib(file_name: str = "base.dt",
                  timeout: float = 3600.0,
                  infobase: str = "") -> dict[str, Any]:
    """Выгружает информационную базу в .dt (DumpIB).

    ВНИМАНИЕ: после 'restore-ib' соединение агента с ИБ теряется.

    Args:
        infobase: Путь к ИБ.
        file_name: Имя итогового .dt файла.
        timeout: Таймаут, секунды.
    """
    cmd = f"infobase-tools dump-ib --file={file_name}"
    return _file_producing(infobase, cmd, file_name, timeout)


@mcp.tool()
def config_restore_ib(file_name: str,
                  timeout: float = 3600.0,
                  infobase: str = "") -> dict[str, Any]:
    """Загружает информационную базу из .dt (RestoreIB).

    ВНИМАНИЕ: разрушающая операция — перезаписывает данные ИБ.
    После выполнения агент теряет соединение с ИБ.

    Args:
        infobase: Путь к ИБ.
        file_name: Имя .dt файла в рабочем каталоге агента.
        timeout: Таймаут, секунды.
    """
    return _run(infobase, f"infobase-tools restore-ib --file={file_name}",
                timeout)


# --------------------------------------------------------------------- #
#  Расширения (есть только в агентском режиме)
# --------------------------------------------------------------------- #
@mcp.tool()
def extension_create(name: str,
                  name_prefix: str,
                  synonym: str = "",
                  lang: str = "ru",
                  purpose: str = "customization",
                  infobase: str = "") -> dict[str, Any]:
    """Создаёт пустое расширение конфигурации.

    ПРОВЕРЕНО ЭМПИРИЧЕСКИ (8.5.1): параметр --synonym фактически обязателен,
    но принимает НЕ литеральную функцию НСтр(), а многоязычную строку
    в кавычках: --synonym="ru = 'Моё расширение'".
    Сообщение платформы «Синоним должен задаваться в формате функции НСтр()»
    вводит в заблуждение.

    Args:
        infobase: Путь к ИБ.
        name: Имя расширения.
        name_prefix: Префикс имён объектов.
        synonym: Синоним (сам текст). Если пусто — будет равен name.
        lang: Код языка для синонима (по умолчанию 'ru').
        purpose: 'customization' | 'add-on' | 'patch'.
    """
    text = (synonym or name).replace('"', "").replace("'", "")
    cmd = (f'config extensions create --extension={name} '
           f'--name-prefix={name_prefix} --purpose={purpose} '
           f'--synonym="{lang} = \'{text}\'"')
    return _run(infobase, cmd, 300)


@mcp.tool()
def extension_delete(name: str | None = None,
                  all_extensions: bool = False,
                  infobase: str = "") -> dict[str, Any]:
    """Удаляет расширение (или все расширения) из ИБ.

    Args:
        infobase: Путь к ИБ.
        name: Имя расширения.
        all_extensions: Удалить все расширения.
    """
    cmd = "config extensions delete"
    if all_extensions:
        cmd += " --all-extensions"
    elif name:
        cmd += f" --extension={name}"
    else:
        return {"ok": False, "error": "укажите name или all_extensions=True"}
    return _run(infobase, cmd, 300)


@mcp.tool()
def extension_properties_get(name: str | None = None,
                  all_extensions: bool = False,
                  infobase: str = "") -> dict[str, Any]:
    """Получает свойства расширений (имя, версия, активность, безопасный режим).

    Args:
        infobase: Путь к ИБ.
        name: Имя расширения.
        all_extensions: Получить по всем расширениям.
    """
    cmd = "config extensions properties get"
    if all_extensions:
        cmd += " --all-extensions"
    elif name:
        cmd += f" --extension={name}"
    else:
        return {"ok": False, "error": "укажите name или all_extensions=True"}
    return _run(infobase, cmd, 300)


@mcp.tool()
def extension_properties_set(name: str,
                  active: bool | None = None,
                  safe_mode: bool | None = None,
                  security_profile: str | None = None,
                  scope: str | None = None,
                  infobase: str = "") -> dict[str, Any]:
    """Меняет свойства расширения (активность, безопасный режим и т.д.).

    Args:
        infobase: Путь к ИБ.
        name: Имя расширения.
        active: Включить/выключить расширение.
        safe_mode: Безопасный режим.
        security_profile: Имя профиля безопасности.
        scope: 'infobase' | 'data-separation'.
    """
    cmd = f"config extensions properties set --extension={name}"
    if active is not None:
        cmd += f" --active={'yes' if active else 'no'}"
    if safe_mode is not None:
        cmd += f" --safe-mode={'yes' if safe_mode else 'no'}"
    if security_profile:
        cmd += f" --security-profile-name={security_profile}"
    if scope:
        cmd += f" --scope={scope}"
    return _run(infobase, cmd, 300)


# --------------------------------------------------------------------- #
#  Файлы и диагностика
# --------------------------------------------------------------------- #
@mcp.tool()
def agent_files(limit: int = 50,
                  infobase: str = "") -> dict[str, Any]:
    """Список файлов, созданных агентом в его рабочем каталоге.

    Args:
        infobase: Путь к ИБ.
        limit: Сколько последних файлов показать.
    """
    try:
        agent = MANAGER.get(infobase)
        return {"ok": True, "base_dir": agent.agent_base_dir,
                "files": agent.list_files()[:limit]}
    except AgentError as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def agent_help(mode: str = "",
                  infobase: str = "") -> dict[str, Any]:
    """Показывает справку агента (help) — список команд и параметров.

    Args:
        infobase: Путь к ИБ.
        mode: Группа команд: '' (общая), 'common', 'options', 'config',
            'infobase-tools'.
    """
    cmd = f"help {mode}".strip()
    return _run(infobase, cmd, 120)


# --------------------------------------------------------------------- #
#  Диагностика кластера
# --------------------------------------------------------------------- #
@mcp.tool()
def cluster_diagnose(server: str = DEFAULT_SERVER) -> dict[str, Any]:
    """Read-only диагностика кластера 1С: порты, rphost, типовые блокеры.

    Вызывайте ПЕРЕД agent_start. Ловит случай «база недоступна ни в одном
    режиме»: rmngr выдаёт порт 1542, а rphost слушают другой диапазон.

    Args:
        server: Имя сервера 1С (по умолчанию из 1C_AGENT_SERVER, иначе localhost).
    """
    try:
        return {"ok": True, **diagnose_cluster(server)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


# --------------------------------------------------------------------- #
#  Вспомогательные
# --------------------------------------------------------------------- #
def _run(infobase: str, command: str, timeout: float) -> dict[str, Any]:
    infobase = resolve_infobase(infobase)
    try:
        agent = MANAGER.get(infobase)
        result = agent.run_checked(command, timeout=timeout)
        return {"infobase": agent.spec.conn_str, **result}
    except AgentError as exc:
        return {"ok": False, "error": str(exc)}


def _file_producing(infobase: str, command: str, expected: str,
                    timeout: float, subdir: str | None = None) -> dict[str, Any]:
    infobase = resolve_infobase(infobase)
    try:
        agent = MANAGER.get(infobase)
        result = agent.run_checked(command, timeout=timeout)
        target = os.path.join(agent.agent_base_dir, "0", subdir) \
            if subdir else None
        found = agent.resolve_output(expected)
        if not found and target:
            candidate = os.path.join(target, expected)
            found = candidate if os.path.isfile(candidate) else None
        result["file"] = found
        if found:
            result["size"] = os.path.getsize(found)
        return {"infobase": agent.spec.conn_str, **result}
    except AgentError as exc:
        return {"ok": False, "error": str(exc)}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
