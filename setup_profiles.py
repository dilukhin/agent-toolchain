"""Read-only composition of an installation profile. No state or remote access."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import os
import re
import sys
from pathlib import Path

from setup_lib import unique_json_object
from setup_tool_skills import tool_skill_bindings
from setup_tools import ToolSpec, parse_tool_specs
from setup_manifest import MANIFEST_SCHEMA
from setup_agent_roles import ADOPTABLE_MODEL_ROLES, MANAGED_ROLE_TEMPLATES

ROOT = Path(__file__).resolve().parent
LIMIT = 64 * 1024
FIELDS = {"tools", "routerai_models", "model", "small_model"}


class ProfileError(ValueError):
    pass


def add_parser(sub):
    profile = sub.add_parser("profile", help="проверка профиля установки без применения")
    check = profile.add_subparsers(dest="profile_command", required=True).add_parser(
        "check", help="показать состав профиля без записи и сетевых запросов")
    choice = check.add_mutually_exclusive_group(required=True)
    choice.add_argument("--profile", choices=("generic", "dilukhin"), help="встроенный набор")
    choice.add_argument("--file", type=Path, help="локальный JSON с составом профиля")
    check.add_argument("--local-config", type=Path, help="параметры этой машины")


def _read(path: Path, *, local: bool):
    label = "локальные параметры" if local else "профиль"
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            raw = stream.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_json_object)
        if not isinstance(value, dict) or type(value.get("schema")) is not int or value.pop("schema") != 1:
            raise ValueError
        if set(value) - (FIELDS | ({"socks"} if local else set())):
            raise ValueError
        return value
    except (OSError, ValueError, RecursionError):
        raise ProfileError(f"Проверьте {label}. Нужен обычный файл JSON схемы 1 с допустимыми полями.") from None


def _selection(values, allowed, label):
    if (not isinstance(values, list) or not all(isinstance(v, str) and v in allowed for v in values)
            or len(values) != len(set(values))):
        raise ProfileError(f"Проверьте список {label}. Разрешены только известные имена без повторов.")
    return sorted(values)


def _validate_endpoint(host, port):
    if (not isinstance(host, str) or not 1 <= len(host) <= 253
            or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", part)
                       for part in host.split("."))
            or type(port) is not int or not 1 <= port <= 65535):
        raise ProfileError("Для proxy-tools укажите имя узла или IPv4 и порт SOCKS5 от 1 до 65535.")
    if re.fullmatch(r"[0-9.]+", host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            raise ProfileError("Проверьте адрес IPv4 для SOCKS5.") from None


def _endpoint(local, enabled, author, env):
    address = local.get("socks", {})
    if "socks" in local and (not enabled or not isinstance(address, dict) or set(address) != {"host", "port"}):
        raise ProfileError("Адрес SOCKS5 требует proxy-tools, host и port.")
    if address:
        _validate_endpoint(address["host"], address["port"])
    if not enabled:
        return None
    if author:
        from proxy_tools import SOCKS_HOST, SOCKS_PORT
        address = address or {"host": SOCKS_HOST, "port": SOCKS_PORT}
    host = env.get("AGENT_TOOLCHAIN_SOCKS_HOST", address.get("host"))
    port = address.get("port")
    if "AGENT_TOOLCHAIN_SOCKS_PORT" in env:
        raw = env["AGENT_TOOLCHAIN_SOCKS_PORT"]
        port = int(raw) if re.fullmatch(r"[0-9]{1,5}", raw) else None
    _validate_endpoint(host, port)
    return host, port


@dataclass(frozen=True)
class InstallationPlan:
    config: dict
    specs: dict[str, ToolSpec]
    bindings: dict[str, dict[str, str]]


def _registry(config):
    registry = config.get("managed_environment") if isinstance(config, dict) else None
    if (not isinstance(registry, dict) or type(registry.get("manifest_schema")) is not int
            or registry["manifest_schema"] != MANIFEST_SCHEMA):
        raise ProfileError("Проверьте версию схемы manifest в настройках ядра.")
    specs, error = parse_tool_specs(registry)
    if error or not specs:
        raise ProfileError("Не удалось проверить реестр инструментов ядра.")
    bindings, error = tool_skill_bindings(registry, specs)
    if error:
        raise ProfileError("Не удалось проверить привязку навыков к инструментам.")
    return InstallationPlan(config, specs, bindings)


def load_config():
    try:
        return json.loads((ROOT / "config_data.json").read_text(encoding="utf-8"),
                          object_pairs_hook=unique_json_object)
    except (OSError, ValueError, RecursionError):
        raise ProfileError("Не удалось прочитать встроенную конфигурацию.") from None


def current_plan():
    """Keep the existing selection until active profile migration is supported."""
    plan = _registry(load_config())
    try:
        defaults = plan.config["config_defaults"]
        agents = defaults["agent_models"]
        markdown = defaults["markdown_models"]
        if not all(isinstance(d, dict) for d in (agents, markdown, plan.config["models"])):
            raise ValueError
        models = [defaults["model"], defaults["small_model"]]
        models.extend(agents[role] for role in ("general", "build", "plan", "explore", *ADOPTABLE_MODEL_ROLES))
        models.extend(markdown[role] for role in MANAGED_ROLE_TEMPLATES)
        if not all(isinstance(model, str) and model.strip() for model in models):
            raise ValueError
    except (KeyError, ValueError, TypeError):
        raise ProfileError("Проверьте модели и назначения ролей в настройках ядра.") from None
    return plan


def compose(config, profile, local, env):
    plan = _registry(config)
    specs, bindings = plan.specs, plan.bindings
    defaults = config["config_defaults"]
    catalog = config["models"]
    author = profile == "dilukhin"
    if author:
        policy = dict(tools=list(specs), routerai_models=list(catalog),
                      model=defaults["model"], small_model=defaults["small_model"])
    elif profile == "generic":
        policy = {}
    elif isinstance(profile, dict):
        policy = profile
    else:
        raise ProfileError("Неизвестный профиль.")
    chosen = {"tools": [], "routerai_models": [], "model": None, "small_model": None}
    direct = {defaults["model"], defaults["small_model"], *defaults["agent_models"].values(),
              *defaults["markdown_models"].values()}
    direct = {name for name in direct if not name.startswith("routerai/")}
    for layer in (policy, local):
        for field in ("tools", "routerai_models"):
            if field in layer:
                chosen[field] = _selection(layer[field], specs if field == "tools" else catalog, field)
        allowed = direct | {"routerai/" + k for k in chosen["routerai_models"]}
        for field in ("model", "small_model"):
            if field in layer:
                value = layer[field]
                if not isinstance(value, str) or value not in allowed:
                    raise ProfileError(f"Проверьте {field} и список включённых моделей.")
                chosen[field] = value
            if chosen[field] is not None and chosen[field] not in allowed:
                raise ProfileError(f"В {field} осталась отключённая модель RouterAI.")
    chosen["tool_skills"] = sorted(skill for name in chosen["tools"] for skill in bindings[name])
    chosen["socks"] = _endpoint(local, "proxy-tools" in chosen["tools"], author, env)
    return chosen


def run(args):
    try:
        config = load_config()
        profile = _read(args.file, local=False) if args.file else args.profile
        local = _read(args.local_config, local=True) if args.local_config else {}
        result = compose(config, profile, local, os.environ)
    except ProfileError as exc:
        print(f"Профиль установки. {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("Не удалось прочитать встроенную конфигурацию.", file=sys.stderr)
        return 2
    print("Предварительная проверка профиля. Установка и личные назначения не изменены.")
    for key, title in (("tools", "Инструменты"), ("tool_skills", "Связанные навыки"),
                       ("routerai_models", "Модели RouterAI")):
        print(f"{title} — {', '.join(result[key]) or 'нет'}")
    print(f"Основная модель — {result['model'] or 'не задана'}")
    print(f"Малая модель — {result['small_model'] or 'не задана'}")
    print("Прокси SOCKS5 — " + ("адрес задан" if result["socks"] else "не выбран"))
    return 0
