"""Opt-in advice through OpenCode's stateless text endpoint, never a project session."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlencode

import setup_model_catalog as catalog
from setup_lib import unique_json_object
from setup_project_preview import server

_MAX_AGE = 24 * 60 * 60
_REFRESH = "Для анализа нужен свежий список моделей. Выполните toolchainctl updates refresh."
_INVALID = "Ответ не прошёл проверку. Назначения сохранены без изменений."
_REASON = re.compile(r"[А-Яа-яЁёA-Za-z0-9 ,.!?«»()–—-]{1,200}")


def _catalog():
    try:
        record = catalog._read(catalog._path())
    except (OSError, ValueError, RecursionError):
        raise ValueError(_REFRESH) from None
    if not record or not 0 <= time.time() - record["checked"] <= _MAX_AGE:
        raise ValueError(_REFRESH)
    return record


def _options(assigned, available):
    result = {}
    for role, current in assigned.items():
        newer = catalog._newer(available, [current])
        if newer and current == current.split("#")[0]:
            result[role] = {"current": current, "candidate": newer[0]}
    return result


def _prompt(options):
    return (
        "Оцени, для каких ролей OpenCode имеет смысл испытать предложенную версию. "
        "Сохраняй действующие назначения при недостатке оснований. Номер версии сам по себе "
        "не доказывает превосходства. Цены, доступ по подписке и результаты тестов неизвестны. "
        "Верни только JSON вида "
        '{"proposals":[{"role":"имя роли","model":"точный candidate","reason":"краткая причина"}]}. '
        "До трёх предложений, по одному на роль. Можно вернуть пустой список. "
        "Причина по-русски до 200 символов, без команд, ссылок или разметки. "
        "Варианты для рассмотрения " + json.dumps(options, sort_keys=True)
    )


def _parse(text, options):
    if not isinstance(text, str) or len(text) > 4096:
        raise ValueError(_INVALID)
    try:
        result = json.loads(text, object_pairs_hook=unique_json_object)
    except (ValueError, RecursionError):
        raise ValueError(_INVALID) from None
    if not isinstance(result, dict) or set(result) != {"proposals"}:
        raise ValueError(_INVALID)
    items = result["proposals"]
    if not isinstance(items, list) or len(items) > 3:
        raise ValueError(_INVALID)
    seen = set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {"role", "model", "reason"}:
            raise ValueError(_INVALID)
        role, reason = item["role"], item["reason"]
        if (not isinstance(role, str) or role not in options or role in seen
                or item["model"] != options[role]["candidate"]
                or not isinstance(reason, str) or not reason.strip() or not _REASON.fullmatch(reason)):
            raise ValueError(_INVALID)
        seen.add(role)
    return items


def _generate(api, config_dir, executor, options, recheck):
    # generate.text resolves models at Global.config, independently of server cwd.
    query = "?" + urlencode({"location[directory]": str(config_dir)})
    deadline = time.monotonic() + 15
    while True:
        models = api("/api/model" + query)["data"]
        # Never copy provider settings (which may contain secrets) into the prompt.
        enabled = {m["providerID"] + "/" + m["id"] for m in models if m.get("enabled") is True}
        if executor in enabled and all(item["candidate"] in enabled for item in options.values()):
            break
        if time.monotonic() >= deadline:
            raise ValueError("OpenCode не подтвердил доступность моделей. " + _REFRESH)
        time.sleep(0.25)
    plugins = api("/api/plugin" + query)["data"]
    if any(p["source"]["type"] != "builtin" for p in plugins):
        raise ValueError("Обнаружены сторонние модули OpenCode. Анализ не запущен.")
    recheck()
    provider, model = executor.split("/", 1)
    reply = api("/api/experimental/generate/text", {
        "model": {"providerID": provider, "id": model}, "prompt": _prompt(options),
    }, timeout=120)
    return reply["data"]["text"]


def _request(config_dir: Path, executor, options, recheck):
    if os.environ.get("OPENCODE_CONFIG_CONTENT") or os.environ.get("OPENCODE_CONFIG"):
        raise ValueError("Обнаружена внешняя конфигурация OpenCode. Анализ не запущен.")
    try:
        with catalog.checked_command() as (executable, version, kwargs):
            if not re.fullmatch(r"(?:opencode\s+)?v?2\.4\.(?:2|6)", version):
                raise ValueError("Анализ проверен только с OpenCode 2.4.2 и 2.4.6.")
            env = dict(kwargs["env"])
            env["OPENCODE_CONFIG_DIR"] = str(config_dir)
            env["PWD"] = kwargs["cwd"]
            for key in ("OLDPWD", "INIT_CWD", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
                env.pop(key, None)
            with server(executable, Path(kwargs["cwd"]), env) as api:
                return _generate(api, config_dir, executor, options, recheck)
    except (OSError, subprocess.SubprocessError, http.client.HTTPException, KeyError, TypeError,
            AttributeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Нет подтверждённого ответа. Проверьте прокси и OpenCode. "
                         "Если запрос ушёл, возможны расходы. Настройки не изменены.") from None


def _answer(question):
    try:
        return input(question).strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def _interactive():
    return sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty()


def advise(config_dir, executor, assigned, unchanged):
    if not _interactive():
        raise ValueError("Для подтверждения анализа запустите toolchainctl models advise в терминале.")
    record = _catalog()
    if not isinstance(executor, str) or executor not in record["available"]:
        raise ValueError("Основная модель не подтверждена каталогом OpenCode. Проверьте toolchainctl models.")
    options = _options(assigned, record["available"])
    if not options:
        print("Для ролей под управлением разработчика нет новых версий. Запрос не отправлен.")
        return None

    def recheck():
        unchanged()
        if _catalog() != record:
            raise ValueError("Список моделей изменился. Повторите анализ.")

    print(f"Анализ выполнит {executor} через OpenCode без инструментов и рабочего сеанса.")
    print("Передадим имена ролей и пары моделей. Личные назначения исключены.")
    for role, pair in options.items():
        print(f"  {role}   {pair['current']} → {pair['candidate']}")
    print("Возможны расходы по вашему тарифу. Цена неизвестна. OpenCode может повторить запрос.")
    if _answer("Отправить запрос? [д/Н] ").casefold() not in ("д", "да", "y", "yes"):
        print("Запрос не отправлен.")
        return None
    recheck()
    proposals = _parse(_request(config_dir, executor, options, recheck), options)
    recheck()
    if not proposals:
        print("Модель предлагает сохранить текущие назначения.")
        return None
    print("Совет модели. Данные о цене и качестве не проверялись.")
    for index, item in enumerate(proposals, 1):
        print(f"  {index}. {item['role']} → {item['model']}   «{item['reason']}»")
    answer = _answer("Номер одной замены для личного закрепления или Enter без изменений: ")
    if answer not in {str(i + 1) for i in range(len(proposals))}:
        print("Назначения не изменены.")
        return None
    recheck()
    choice = proposals[int(answer) - 1]
    return choice["role"], choice["model"]
