"""Global OpenCode model choices. Only explicit advise can request a generation."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import setup_agent_roles as roles
import setup_migration as migration
from setup_model_catalog import show_models
from setup_agent_inventory import _safe_model
from setup_lib import atomic_write, backup_file, parse_jsonc_object, sha256_bytes
from setup_manifest import load_manifest, save_manifest

ROOT = Path(__file__).resolve().parent
CONFIG = "OpenCode config"


def add_cli_parser(sub):
    models = sub.add_parser("models", help="показать глобальные модели OpenCode и рекомендации")
    actions = models.add_subparsers(dest="models_command")
    actions.add_parser("advise", help="спросить совета у основной модели после подтверждения расходов")
    change = actions.add_parser("set", help="изменить одну роль")
    change.add_argument("role", help="default, small_model или имя роли")
    change.add_argument("choice", help="поставщик/модель, recommended или inherit")


def _parts(role):
    if role in ("default", "small_model"):
        return ("model" if role == "default" else role,)
    return ("agent", role, "model")


def recommendations(defaults=None):
    if defaults is None:
        defaults = json.loads((ROOT / "config_data.json").read_text(encoding="utf-8"))["config_defaults"]
    return {"default": defaults["model"], "small_model": defaults["small_model"],
            **defaults["agent_models"], **defaults["markdown_models"]}


def _publish(path, before, after, state, original, manifest, component):
    if before == after and original == manifest:
        print("Назначение уже действует.")
        return
    mp = state / "manifest.json"
    if path.is_symlink() or path.read_bytes() != before or load_manifest(mp) != (original, None, False):
        raise ValueError("Настройки изменились. Повторите проверку.")
    if before != after:
        backup_file(path, state, component)
        if path.is_symlink() or path.read_bytes() != before or load_manifest(mp) != (original, None, False):
            raise ValueError("Настройки изменились при резервном копировании")
        atomic_write(path, after)
    if path.read_bytes() != after or load_manifest(mp) != (original, None, False):
        raise ValueError("Данные изменились во время записи. Проверьте конфигурацию.")
    save_manifest(mp, manifest)
    if load_manifest(mp) != (manifest, None, False) or path.read_bytes() != after:
        raise ValueError("Проверьте результат записи")
    print("Назначение сохранено.")


def _set_json(role, value, follow, data, record, before, formatted, local):
    parts = _parts(role)
    pointer = migration._json_pointer(parts)
    managed = record["managed_paths"]
    if pointer not in managed and pointer not in record.get("local_model_paths", []):
        raise ValueError("Нет записи об этом поле. Сначала выполните toolchainctl apply")
    updated = copy.deepcopy(data)
    if value is None:
        agent = updated.get("agent", {}).get(role)
        if agent is not None:
            agent.pop("model", None)
    else:
        error = migration._set_path_value(updated, parts, value)
        if error:
            raise ValueError(error)
    after = before
    if updated != data:
        if formatted:
            raise ValueError("В JSONC есть комментарии или завершающие запятые. Измените модель в файле.")
        after = (json.dumps(updated, ensure_ascii=False, indent=2) + "\n").encode()
    if follow:
        local.discard(pointer)
        managed[pointer] = migration._semantic_hash(value)
    else:
        local.add(pointer)
    for key in local:
        managed.pop(key, None)
    if local:
        record["mode"] = migration.OPENCODE_LOCAL_MODE
        record["local_model_paths"] = sorted(local)
    else:
        record["mode"] = migration.OPENCODE_SEMANTIC_MODE
        record.pop("local_model_paths", None)
    record["sha256"] = sha256_bytes(after)
    return after


def _template(path, role, record):
    label = f"agent-toolchain:templates/agents/{role}.md"
    if (not isinstance(record, dict) or record.get("source") != label or record.get("path") != str(path)
            or path.parent.is_symlink() or path.is_symlink() or not path.is_file()):
        raise ValueError("Проверьте принадлежность файла агента и выполните toolchainctl apply")
    raw = path.read_bytes()
    source = (ROOT / "templates" / "agents" / path.name).read_bytes()
    current, local = roles.inspect_template_choice(source, raw, record)
    return raw, source, current, local


def _show(routes, data, config_dir, files, local):
    print("Глобальные настройки OpenCode. Проект и сеанс могут изменить выбор.")
    print(f"{'Роль':<20} {'Задано':<30} {'Рекомендация':<28} Управление")
    agents = data.get("agents", {})
    for role, recommended in routes.items():
        path = config_dir / "agents" / f"{role}.md"
        pointer = migration._json_pointer(_parts(role))
        exists, model = migration._path_value(data, _parts(role))
        personal = pointer in local
        note = ""
        if role in roles.MANAGED_ROLE_TEMPLATES:
            try:
                _, _, model, personal = _template(path, role, files.get(roles.role_component(role)))
                if exists:
                    note = "JSON и Markdown"
                exists = model is not None
            except (OSError, ValueError):
                note = "проверьте файл агента"
        elif path.exists() or path.is_symlink():
            note = "есть файл агента"
        if isinstance(agents, dict) and role in agents:
            note = "есть agents (V2)"
            spec = agents[role]
            if isinstance(spec, dict) and "model" in spec:
                model, exists = spec["model"], True
        shown = (_safe_model(model) or "не распознано") if exists else "—"
        owner = note or ("OpenCode" if not exists else "вручную" if personal else "разработчик")
        print(f"{role:<20} {shown:<30} {recommended:<28} {owner}")
    print("Изменить одну роль — toolchainctl models set <роль> <поставщик/модель | recommended | inherit>")


def _advice_inputs(routes, data, config_dir, files, local):
    """Only proven developer-controlled assignments can be offered for changes."""
    inputs = {}
    evidence = {}
    record = files[CONFIG]
    agents = data.get("agents", {})
    if not isinstance(agents, dict):
        raise ValueError("Проверьте настройки agents V2")
    for role, recommended in routes.items():
        path = config_dir / "agents" / f"{role}.md"
        pointer = migration._json_pointer(_parts(role))
        exists, model = migration._path_value(data, _parts(role))
        if role in agents:
            continue
        if role in roles.MANAGED_ROLE_TEMPLATES:
            if exists:
                continue
            raw, source, model, personal = _template(path, role, files.get(roles.role_component(role)))
            evidence[role] = sha256_bytes(raw)
            if personal or roles.model_line(raw)[1] != roles.model_line(source)[1]:
                continue
        elif (pointer in local or pointer not in record["managed_paths"]
              or path.exists() or path.is_symlink()):
            continue
        if model == recommended:
            inputs[role] = model
    return inputs, evidence


def run(args, config_dir: Path, state: Path, status):
    routes = recommendations()
    path = config_dir / "opencode.jsonc"
    mp = state / "manifest.json"
    if status == "outdated" or not path.is_file() or path.is_symlink() or mp.is_symlink():
        raise ValueError("Сначала проверьте установку командой toolchainctl check")
    original, error, pending = load_manifest(mp)
    if error or pending:
        raise ValueError(error or "Сначала выполните toolchainctl apply")
    manifest = copy.deepcopy(original)
    files = manifest["managed_files"]
    record = files.get(CONFIG)
    if not isinstance(record, dict) or record.get("path") != str(path):
        raise ValueError("Нет подтверждённой записи OpenCode config")
    before = path.read_bytes()
    data, error, formatted = parse_jsonc_object(before)
    if error or data is None:
        raise ValueError(error or "Проверьте JSONC")
    local, drift, error = migration.inspect_model_choices(data, record)
    if error:
        raise ValueError(error)
    if not args.models_command:
        _show(routes, data, config_dir, files, local)
        show_models(routes)
        if drift:
            raise ValueError("Обнаружены изменения управляемых полей. Выполните toolchainctl diff opencode-config")
        return 0
    if (config_dir / "opencode.json").exists():
        raise ValueError("Обнаружен второй глобальный файл настроек. Проверьте toolchainctl agents inspect")
    if args.models_command == "advise":
        from setup_model_advice import advise

        if drift or not isinstance(data.get("agents", {}), dict) or "default" in data.get("agents", {}):
            raise ValueError("Проверьте управляемые поля и настройки agents V2")
        inputs, evidence = _advice_inputs(routes, data, config_dir, files, local)

        def unchanged():
            if (path.is_symlink() or mp.is_symlink() or path.read_bytes() != before
                    or load_manifest(mp) != (original, None, False)
                    or (config_dir / "opencode.json").exists() or recommendations() != routes
                    or _advice_inputs(routes, data, config_dir, files, local) != (inputs, evidence)):
                raise ValueError("Настройки изменились. Повторите анализ.")

        selection = advise(config_dir, data.get("model"), inputs, unchanged)
        if selection is None:
            return 0
        role, choice = selection
    else:
        role, choice = args.role, args.choice
    if role not in routes:
        raise ValueError("Неизвестная роль. Список — toolchainctl models")
    follow = choice == "recommended"
    value = routes[role] if follow else None if choice == "inherit" else choice
    if value is not None and _safe_model(value) != value:
        raise ValueError("Ожидается поставщик/модель")
    if role in ("default", "small_model") and (value is None or "#" in value):
        raise ValueError("Для этой настройки укажите модель без варианта или recommended")
    md = config_dir / "agents" / f"{role}.md"
    agents = data.get("agents", {})
    if drift or not isinstance(agents, dict) or role in agents:
        raise ValueError("Проверьте управляемые поля и настройки agents V2. Файлы сохранены.")
    if role in roles.MANAGED_ROLE_TEMPLATES:
        if migration._path_value(data, _parts(role))[0]:
            raise ValueError("Назначения есть и в JSON, и в Markdown. Проверьте toolchainctl agents inspect")
        component = roles.role_component(role)
        raw, source, current, _ = _template(md, role, files.get(component))
        if args.models_command == "advise" and sha256_bytes(raw) != evidence.get(role):
            raise ValueError("Файл агента изменился. Повторите анализ.")
        if roles.model_line(raw)[1] != roles.model_line(source)[1]:
            raise ValueError("Сначала примените обновление шаблона агента")
        after = raw if current == value else roles.template_model(source, value)
        files[component] = roles.template_record(md, files[component]["source"], after, not follow)
        _publish(md, raw, after, state, original, manifest, component)
    else:
        if md.exists() or md.is_symlink():
            raise ValueError("У роли есть отдельный файл агента. Проверьте toolchainctl agents inspect")
        after = _set_json(role, value, follow, data, record, before, formatted, local)
        _publish(path, before, after, state, original, manifest, CONFIG)
    return 0
