# Global AGENTS ownership и миграция

## Цель

`~/.config/opencode/AGENTS.md` (Windows: `%USERPROFILE%\.config\opencode\AGENTS.md`) считается пользовательским/агентским документом. `agent-toolchain` не владеет файлом целиком и не должен считать изменение текста вне своей зоны конфликтом.

Управляемые инструкции разделяются на две части:

1. маленький bootstrap-блок внутри глобального `AGENTS.md`;
2. отдельный полностью managed-файл `agent-toolchain/managed-instructions.md` в том же OpenCode config tree.

Целевой layout:

```text
<OpenCode config>/AGENTS.md
<OpenCode config>/agent-toolchain/managed-instructions.md
```

Bootstrap-блок содержит критический guard, стабильную ссылку на managed-файл и правило не редактировать только сам блок. Пользовательские/машинные/агентские инструкции размещаются вне managed-маркеров.

## Ownership

`global AGENTS.md`:

- ownership только bootstrap-блока;
- surrounding text не хэшируется как managed content;
- изменение surrounding text — нормальное состояние, не `modified/conflict`;
- изменение managed bootstrap-блока — `modified/conflict`;
- manifest хранит `path`, `source`, `mode=bootstrap-block-v1`, `block_sha256`.

`OpenCode managed instructions`:

- весь файл принадлежит `agent-toolchain`;
- обычный `check` read-only;
- обычный `apply` создаёт/обновляет только доказанно managed файл;
- локально изменённый managed-файл сохраняется и даёт `modified/conflict`;
- явный `--force` может заменить только этот доказанно managed файл после backup.

## Bootstrap markers

Новая product identity:

```text
<!-- agent-toolchain:managed:start:v1 -->
...
<!-- agent-toolchain:managed:end:v1 -->
```

Legacy markers `opencode_setup:managed:*` распознаются только как источник one-way migration.

## One-way migration

### Existing block ownership

Если manifest доказывает ownership legacy managed-блока и фактический block hash совпадает с сохранённым `block_sha256`, `apply`:

1. делает backup `AGENTS.md`;
2. заменяет только legacy block на новый bootstrap block;
3. сохраняет surrounding user text; технически допустима нормализация завершающего перевода строки при пересборке документа;
4. создаёт/проверяет `agent-toolchain/managed-instructions.md`;
5. переводит manifest в `bootstrap-block-v1`.

Если legacy managed block был локально изменён, обычный `apply` не перезаписывает его.

### Legacy whole-file ownership, файл не изменён

Если текущий hash файла совпадает с hash из валидного manifest, весь старый payload доказанно owned. `apply` может безопасно заменить его новым bootstrap-документом после backup и записать block ownership.

### Legacy whole-file ownership, есть локальные добавления

Автоматическая миграция разрешена только когда предыдущий manifest hash соответствует известному historical managed payload и этот historical payload присутствует в текущем файле ровно один раз и без изменений. Текст до/после него считается surrounding user text и сохраняется.

Это покрывает текущий ILUKHIN-case: прежний managed `AGENTS.md` + добавленная инструкция `host-safety.md`.

Если historical payload не удаётся доказанно выделить (замены/удаления внутри него, неизвестная предыдущая версия, несколько совпадений), состояние остаётся `modified/conflict`. `--force` не должен превращать неоднозначный legacy whole-file в автоматическую destructive migration.

### Existing user file without ownership

Если `AGENTS.md` существует, не содержит conflicting managed markers и не имеет ownership metadata, `apply` делает backup и добавляет bootstrap block, не меняя существующий текст.

## Порядок apply

Перед mutation строится read-only migration plan для `AGENTS.md`. Если он неоднозначен — writes не выполняются.

После успешного preflight сначала reconciliate полностью managed `managed-instructions.md`; только если он безопасно `up-to-date/configured`, меняется bootstrap block. Это исключает появление ссылки на unresolved/foreign managed instructions.

## Acceptance

Обязательные regressions:

- fresh user `AGENTS.md` + bootstrap append;
- user text added after migration остаётся `up-to-date` и byte-preserved;
- migration existing legacy block с surrounding text;
- migration unmodified legacy whole-file;
- migration ILUKHIN whole-file + appended `host-safety` rule с сохранением строки;
- ambiguous modified legacy whole-file fail closed без mutation;
- modified bootstrap block conflict;
- modified managed instructions conflict;
- `check` strictly read-only;
- repeat `apply` no-op;
- Windows + Linux.

## Выбор инструмента чтения

Команды `toolchainctl apply` и `toolchainctl update --apply` добавляют в управляемый блок короткую подсказку для основного агента `build` на Windows и Linux. Отдельная команда `update` обновляет только установщик. Подсказка доступна с начальной инструкцией в новом сеансе, если OpenCode загружает глобальный файл. Владельцу не нужно копировать её в проекты. Один глобальный текст могут видеть и другие роли. Дочерним агентам он не поручает никаких действий. Ограничения проекта и роли продолжают действовать.

Для обычных файлов рекомендуются доступные `read`, `glob` и `grep`, когда инструмент решает задачу полностью. Для локальной проверки Git нужны подтверждённая привязка к конкретной дочерней рабочей копии и фактическая доступность совместимого `git_revision`. Совпадения имени недостаточно. Путь не передают. Режим `refs` должен вернуть обе локальные ссылки в заданном порядке. В `verify` нужен полный идентификатор коммита. Подсказка не устанавливает инструмент, не включает профиль, не выдаёт доверие и не снимает запрос разрешения. Выбор средства при отказе не пересматривают ради обхода. Установка отдельного навыка для запуска программ по [№178](https://github.com/dilukhin/agent-toolchain/issues/178) сюда не входит.

### Как проверить или отключить подсказку

1. Выполните `toolchainctl check`. Строка `global AGENTS.md` показывает состояние файла. Строка `OpenCode tool choice` сообщает, будет ли после применения стандартная подсказка. При конфликте сначала проверьте локальные изменения, не заменяйте их автоматически.
2. Чтобы отказаться от подсказки, добавьте в **глобальный** `AGENTS.md` вне управляемых маркеров собственный раздел с точным заголовком `## Выбор инструмента чтения`. Заголовок распознаётся по строке, в том числе внутри примера Markdown. Достаточно строки «Стандартная подсказка отключена» под заголовком. Можно написать свои правила. Конкретный проект может уточнять выбор независимо от этого раздела.
3. Проверьте прогноз через `toolchainctl check`. После обычного `toolchainctl apply` начните новый сеанс. Раздел владельца сохранится при следующих обновлениях. Чтобы вернуть стандартную подсказку, уберите или переименуйте свой раздел и повторите проверку и применение. Это не меняет доступность инструментов и разрешений.

[Испытание](../tests/test_tool_choice_instructions.py) подменяет получение установщика и запуск дочерних программ. Оно проверяет передачу управления от `update --apply` и реальное обновление временного файла. В пределах этой проверки при переходе со старого блока и повторном применении ожидается ноль обращений к консольному вводу. При повторе не создаётся вторая копия раздела или резервная копия файла. Проверка не измеряет действия владельца в OpenCode. Фактический выбор инструмента, видимые запросы, затраты контекста и эффект политики проверяются отдельно по [№179](https://github.com/dilukhin/agent-toolchain/issues/179) и [№181](https://github.com/dilukhin/agent-toolchain/issues/181).
