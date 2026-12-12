"""Compare the normalized candidate to the accepted catalog before any push."""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path

# See docs/routerai_catalog_updates_ru.md for the calibration sample.
# Symmetric ratio (warn, stop), absolute RUB per million (warn, stop).
LIMITS = {
    "prompt": (2, 20, 150, 1000),
    "completion": (2, 20, 250, 4000),
    "input_cache_read": (2, 100, 30, 100),
}
WARN_DROP_PERCENT = 3
BLOCK_DROP_PERCENT = 10
BLOCK_LOSSES = 2
MAX_ROWS = 16


def _price(model, field):
    raw = model.get("pricing", {}).get(field)
    if raw is None:
        return None
    price = Decimal(raw)
    if not price.is_finite() or price < 0 or not -60 <= price.adjusted() <= 18:
        raise ValueError("invalid normalized price")
    return price * 1_000_000


def _amount(value):
    return "—" if value is None else format(value.normalize(), "f")


def _change(before, after, field):
    if before == after:
        return None
    if before is None or after is None:
        return "warning", "добавлена цена" if before is None else "нет цены", "—", "—"
    warn, stop, warn_abs, stop_abs = LIMITS[field]
    low, high = sorted((before, after))
    delta = after - before
    if low == 0:
        level = "blocking" if high >= stop_abs else "warning"
        reason = "переход через ноль"
    elif high >= stop * low or abs(delta) >= stop_abs:
        level, reason = "blocking", "скачок цены"
    elif high >= warn * low or abs(delta) >= warn_abs:
        level, reason = "warning", "изменение цены"
    else:
        return None
    relative = f"{delta * 100 / before:+.2f}%" if before else "—"
    return level, reason, _amount(abs(delta)), relative


def _priced_count(models):
    return sum(all(model.get("pricing", {}).get(k) is not None for k in ("prompt", "completion"))
               for model in models.values())


def assess(previous, candidate, policy):
    old, new, curated = previous["models"], candidate["models"], policy["models"]
    if not all(isinstance(group, dict) and group for group in (old, new, curated)):
        raise ValueError("invalid catalog or policy")
    drop = 100 * (len(old) - len(new)) / len(old)
    old_count, new_count = _priced_count(old), _priced_count(new)
    price_drop = 100 * (old_count - new_count) / old_count if old_count else 0
    missing = incomplete = unavailable = lost = vanished = zeroed = affected = 0
    rows = []
    for model_id in sorted(curated):
        before = {k: _price(old.get(model_id, {}), k) for k in LIMITS}
        after = {k: _price(new.get(model_id, {}), k) for k in LIMITS}
        absent = model_id not in new
        priced = after["prompt"] is not None and after["completion"] is not None
        disappeared = absent and model_id in old
        invalidated = not priced and before["prompt"] is not None and before["completion"] is not None
        to_zero = any(before[k] and after[k] == 0 for k in ("prompt", "completion"))
        vanished += disappeared
        zeroed += to_zero
        lost += invalidated
        affected += disappeared or invalidated or to_zero
        missing += absent
        incomplete += not absent and not priced
        unavailable += not priced
        for field in LIMITS:
            a, b = before[field], after[field]
            change = _change(a, b, field)
            if change:
                level, reason, absolute, relative = change
                if absent:
                    reason = "модель исчезла"
                rows.append((level, model_id, field, reason, _amount(a), _amount(b), absolute, relative))

    mass_loss = affected >= BLOCK_LOSSES
    catalog_block = drop >= BLOCK_DROP_PERCENT and len(old) - len(new) >= BLOCK_LOSSES
    price_block = price_drop >= BLOCK_DROP_PERCENT and old_count - new_count >= BLOCK_LOSSES
    blocked = (catalog_block or price_block or mass_loss
               or any(r[0] == "blocking" for r in rows))
    warned = max(drop, price_drop) >= WARN_DROP_PERCENT or unavailable or rows
    result = "blocking" if blocked else "warning" if warned else "ok"
    lines = [
        f"### RouterAI · {result}",
        "",
        f"Моделей {len(old)} → {len(new)} ({-drop:+.2f}%). "
        f"С парой цен {old_count} → {new_count} ({-price_drop:+.2f}%). "
        f"В ручном списке {len(curated)}, "
        f"отсутствуют {missing}, с неполной ценой {incomplete}. "
        f"Недоступных цен {unavailable}, из них новых {lost}.",
    ]
    if drop >= WARN_DROP_PERCENT:
        lines.append("- Сокращение каталога достигло порога " +
                     ("блокировки." if catalog_block else "предупреждения."))
    if price_drop >= WARN_DROP_PERCENT:
        lines.append("- Сократилось число моделей с обеими обязательными ценами.")
    if mass_loss:
        lines.append(f"- Блокировка. Исчезли модели ({vanished}), потеряны пары цен ({lost}) "
                     f"или обнулены ставки ({zeroed}) в ручном списке.")
    if rows:
        lines += [
            "", "Цены и абсолютная разница указаны в рублях за миллион токенов.", "",
            "| Уровень | Модель | Поле | Причина | Было | Стало | Разница | Изменение |",
            "|---|---|---|---|---:|---:|---:|---:|",
        ]
        for row in sorted(rows)[:MAX_ROWS]:
            lines.append("| " + " | ".join(row) + " |")
        if len(rows) > MAX_ROWS:
            lines.append(f"\nПоказано {MAX_ROWS} из {len(rows)} изменений.")
    return result, "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("policy", type=Path)
    args = parser.parse_args(argv)
    try:
        result, report = assess(*(json.loads(p.read_text(encoding="utf-8"))
                                  for p in (args.baseline, args.candidate, args.policy)))
    except (OSError, ValueError, ArithmeticError, KeyError, TypeError, AttributeError):
        print("RouterAI: invalid catalog comparison input", file=sys.stderr)
        return 2
    print(report, end="")
    return 1 if result == "blocking" else 0


if __name__ == "__main__":
    raise SystemExit(main())
