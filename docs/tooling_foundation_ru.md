# ToolSpec, installed runtime и ownership manifest schema 2

## Статус

Документ описывает реализованный фундамент `agent-toolchain` на переходной ветке переименования `opencode_setup → agent-toolchain`.

Реализованы:

- stdlib-only bootstrap управляющего core без общего Python venv;
- `toolchainctl check/apply`;
- manifest schema 2;
- ToolSpec schema 1;
- первый production deployer `git + python-venv` с policy `follow-branch` и `pinned-tested`;
- отдельные runtime для `ssh_relay` и `agent-safe`;
- stable public entrypoints `ssh_relay` и `safe`;
- exact-ref skill reconciliation из того же commit, что runtime;
- Windows user PATH ownership и Linux PATH diagnostics;
- one-way import legacy `opencode_setup` state.

Реализован stdlib-only builtin `proxy-tools` с командами `opencode-proxied` и `codex-proxied`.
`tunnelctl` управляется через `go-binary` ToolSpec с `pinned-tested` SHA. Исходники собираются во временной чистой копии, бинарник публикуется в versioned release, его SHA-256 проверяется по ownership marker. Первый `apply` требует Git, Go 1.22+ и OpenSSH client; готовые артефакты с контрольными суммами остаются будущим этапом. Проверка версии установленного бинарника не пишет журнал, а reconciliation не запускает и не останавливает туннель.

External CLI inventory (`opencode`, `codex`) остаётся read-only и не записывается
как owned state. `toolchainctl updates refresh/show` использует отдельный
атомарный cache с TTL 24 часа; `check` cache не обновляет. При запуске proxy
launcher выполняется SOCKS5 handshake, затем создаётся отдельный ephemeral
HTTP-to-SOCKS bridge и после завершения дочернего CLI закрывается. Ошибка
SOCKS не запускает VPN или `tunnelctl`.
Ошибки отдельных соединений bridge не выводятся в терминал дочернего CLI:
обычные разрывы игнорируются, неожиданные исключения записываются в
`<AGENT_TOOLCHAIN_DATA_DIR>/log/proxy-tools.log` (по умолчанию
`~/.local/share/agent-toolchain/log/proxy-tools.log` на Linux).
Если приватный журнал недоступен, launcher завершается до запуска CLI.

При обычном интерактивном запуске OpenCode 2 `opencode-proxied` автоматически
добавляет `--standalone`. Общий фоновый сервер может пережить оболочку и сохранить
адрес её уже закрытого временного прокси. Отдельный сервер живёт вместе с текущим
запуском; уже работающая общая служба и её настройки не изменяются.
Аргументы каталога, продолжения сессии и начального запроса сохраняются.
Явные `--server`/`--standalone`, справка, подкоманды, OpenCode 1 и Codex передаются
как есть. Для подкоманд OpenCode 2, поддерживающих отдельный сервер, режим нужно
указывать явно, например `opencode-proxied run --standalone "Запрос"`.
`toolchainctl check` проверяет оболочку, но не доступ к поставщикам моделей.
Подтверждённый вручную способ восстановления: `opencode-proxied --standalone`.

### Проверка обновлений внешних программ

`toolchainctl updates refresh` записывает в отдельный кэш результат проверки
каждой программы; `toolchainctl updates show` читает его. Команды не устанавливают
и не обновляют OpenCode или Codex. Схема кэша остаётся `1`; поле `reason` содержит
пояснение нейтрального состояния, поле `error` — причину неудачного запроса.

| Состояние | Значение |
|---|---|
| `not_installed` | Программа не найдена в PATH; внешний запрос пропущен |
| `conflict` | Обнаружен конфликт способов установки; запрос и рекомендация пропущены |
| `unsupported` | Для способа установки или версии нет поддерживаемой проверки |
| `ok` | Источник вернул корректную последнюю версию |
| `error` | Поддерживаемый запрос не выполнен или ответ некорректен |

Для отдельно установленного стабильного OpenCode 2 используется
`https://opencode.ai/update/api/latest/cli/npm` — источник метаданных официального
установщика. Запрос ограничен временем ожидания (по умолчанию 3 секунды) и размером
ответа (64 КиБ). Проверяются версия и имя пакета из `metadata.package`;
установщик не скачивается и не
выполняется. Для Chocolatey по умолчанию остаются 3 секунды.
Для `npm view` действуют те же ограничения, что при проверке пакетов установщиком.
На сетевую попытку отводится 10 секунд, разрешён один повтор, на весь процесс — 30 секунд.
Настройки действуют только для дочернего процесса. Два независимых запроса выполняются
параллельно. Ожидание каталога моделей и определение установленных программ в эти 30 секунд не входят.

При ошибке npm поле `latest_version` остаётся пустым. Для того же пакета и установленной
версии поле `last_success` хранит только номер версии и время успешного запроса.
Историческая запись не используется для рекомендации обновления. Старый кэш без
имени пакета не подтверждает совпадение. Исходный текст ошибки npm не сохраняется.

Отдельные сборки OpenCode 1, предварительные сборки и версии,
которые не удалось определить, получают `unsupported`.

Сопоставление версий учитывает префиксы `opencode v…`, `codex-cli …` и `v…`,
числовой порядок и предварительные версии. Метка сборки после `+` не влияет на
порядок. Рекомендация появляется только для более новой версии; более старая
версия источника не предлагается для установки. Изменение версии или способа
установки после создания кэша требует `toolchainctl updates refresh`.
Запуск оболочки читает кэш проверки версий без отдельного сетевого запроса.

Отдельный процесс GitHub Actions `Проверить источник обновлений OpenCode`
можно запустить вручную для проверки настоящего ответа официального сервиса.
Он не устанавливает OpenCode и не меняет пользовательский кэш. Обычные тесты
проверяют структуру ответа без зависимости от доступности внешнего сервиса.

Официальные исходники, по которым проверен контракт OpenCode 2:
[установщик v2.0.22](https://github.com/anomalyco/opencode/blob/v2.0.22/install)
и [механизм обновлений v2.0.22](https://github.com/anomalyco/opencode/blob/v2.0.22/packages/cli/src/services/updater.ts).

## Manifest schema 2

Ownership manifest содержит обязательные разделы:

```json
{
  "schema": 2,
  "managed_files": {},
  "credentials": {},
  "managed_tools": {},
  "managed_path_entries": {}
}
```

### `managed_files`

Управляемые файлы: path/source/SHA-256 установленного содержимого. Сюда относятся OpenCode managed files и опубликованные skills.

Для external tool skill `source` содержит точный tool/ref/path, например:

```text
tool:ssh_relay@<40-hex-sha>:opencode/skills/ssh-relay/SKILL.md
```

### `credentials`

Хранит только metadata credential (`provider`, `mode`, `path`). Secret и его hash в manifest не записываются.

### `managed_tools`

Фиксирует доказанное владение installed runtime:

- owner;
- source/repository;
- exact source ref;
- runtime family;
- runtime path;
- public entrypoints и их targets;
- health contract;
- supported platforms.

Developer checkout в ownership installed runtime не входит.

### `managed_path_entries`

Содержит только PATH entries, которые toolchain сам добавил и которыми вправе управлять. Уже существующий совпадающий PATH entry не присваивается задним числом.

### Migration schema 1 → 2

Известный schema 1 мигрируется в памяти без destructive действий. `check` только сообщает необходимость migration. `apply` сохраняет schema 2 после успешного reconciliation. Неизвестная schema или неверные типы секций дают conflict.

## ToolSpec schema 1

ToolSpec описывает production contract инструмента:

- `source`;
- `repo` и source policy для Git source: либо immutable `ref`, либо production `branch`;
- `runtime`;
- `update_policy`;
- `entrypoints`;
- `health_contract`;
- `platforms`;
- `project_directory` как metadata source/developer project, а не runtime location.

Для production Python tools declarative policy поддерживает два режима:

```text
source=git
runtime=python-venv
update_policy=follow-branch
branch=<production branch>
```

или:

```text
source=git
runtime=python-venv
update_policy=pinned-tested
ref=<exact 40-hex commit>
```

Parsing/validation ToolSpec не выполняет network I/O. Отдельная source-resolution phase ровно один раз за reconciliation-run разрешает каждый `follow-branch` в exact 40-hex SHA и передаёт downstream deployer immutable execution ToolSpec. Runtime и tool-owned skills используют один и тот же resolved SHA. При недоступности источника запрос получает `failed`. Отсутствующая ветка, неоднозначный или некорректный ответ дают `modified/conflict`. Для `apply` оба случая блокируют изменение управляемых инструментов до записи. Для `check` проверки остальных инструментов, PATH и манифеста продолжаются, код возврата — 2. Инструмент без подтверждённого SHA и его навыки исключаются из этой проверки. Подменять SHA значением из кэша нельзя.

Unsupported combinations fail closed.

## Bootstrap core

`bootstrap_linux.sh` / `bootstrap_windows.ps1` используют базовый Python 3.10+ и `bootstrap_core.py`.

Цель bootstrap — установить/обновить сам управляющий core:

```text
repository checkout
      ↓ fingerprint + compile validation
staging core
      ↓ atomic publish
agent-toolchain/core
      ↓
stable toolchainctl entrypoint
```

Общий bootstrap venv отсутствует. Bootstrap не устанавливает Paramiko или другие helper dependencies.

Core принимается как управляемый только при корректном `.agent-toolchain-managed-core.json` **и** совпадении сохранённого fingerprint с фактическим установленным payload. Чужой или локально изменённый core path и чужой `toolchainctl` не перезаписываются. Preflight entrypoint выполняется до core mutation. Повторный bootstrap неизменного fingerprint — no-op; backup создаётся только при реальном обновлении доказанно managed и неизменённого core.

## Python managed runtime

Для `ssh_relay` и `agent-safe` lifecycle:

```text
ToolSpec repo@exact-ref
   ↓
exclusive reserve final versioned release path
   ↓
create venv directly at final path
   ↓ pip install git+repo@exact-ref (non-editable)
health through installed entrypoint at final path
   ↓
write ownership marker
   ↓
stable managed entrypoint
   ↓
manifest.managed_tools
```

Python `venv` не считается relocatable runtime: POSIX console-script shebang и часть Windows launcher metadata могут содержать абсолютный путь interpreter. Поэтому venv нельзя безопасно собрать под `.tmp-*` и затем перенести rename-операцией. Deployer сначала эксклюзивно создаёт exact versioned release directory и строит venv непосредственно внутри него.

Если install, health или запись ownership marker завершается ошибкой, удаляется только release directory, который доказанно был создан **этим же текущим запуском**. Если final path существовал до запуска, появился конкурентно или его ownership не доказан, содержимое не удаляется и reconciliation завершается conflict. Ownership marker пишется только после успешного health.

Release path включает exact ref, поэтому новая версия создаётся рядом с предыдущей, а не модифицирует source checkout или старый release.

Health выполняется через реальный установленный entrypoint. Для `ssh_relay` `doctor` реально импортирует `paramiko` без network/SSH, что предотвращает прежний false-positive `--version`/`--help` health.

Если базовый Python не имеет `venv/ensurepip`, `check` сообщает prerequisite read-only, а `apply` прекращается до создания runtime directory.

## Stable entrypoint

Linux public command — symlink в `~/.local/bin` на command внутри versioned venv.

Windows public command — owned `.cmd` в `%LOCALAPPDATA%\agent-toolchain\bin`, вызывающий command внутри versioned venv.

Если public path уже существует и ownership не доказан, toolchain сохраняет его и сообщает conflict. PATH shadowing диагностируется отдельно.

## Skills и source/runtime consistency

External helper skills больше не берутся из tracking checkout.

Для каждого ToolSpec skill paths связываются с tool metadata, затем:

1. во временном каталоге инициализируется Git repository;
2. fetch выполняется по exact ToolSpec SHA;
3. checkout detached `FETCH_HEAD`;
4. `rev-parse HEAD` обязан совпасть с resolved exact SHA;
5. SKILL.md проходит validation;
6. source checkout удаляется;
7. validated payload публикуется как owned versioned skill bundle;
8. destination reconciles через `managed_files`.

Таким образом runtime и skill происходят из одного exact commit.

Монолитный legacy `setup_core` пока сохраняется для уже проверенной OpenCode/npm/config policy. При штатном вызове из `toolchainctl` внутренний adapter отключает только старую helper-repository/skill секцию, чтобы developer tracking checkout не становился production dependency. Прямой вызов `setup_core` остаётся внутренним regression contract, не пользовательским интерфейсом.

## PATH

### Windows

`toolchainctl apply` добавляет `%LOCALAPPDATA%\agent-toolchain\bin` в user PATH только если entry отсутствует, не меняя порядок и другие entries. Собственное изменение записывается в manifest.

### Linux

Target — `~/.local/bin`. Toolchain не редактирует произвольные `.profile`, `.bashrc`, `.zshrc` и т.п.; отсутствие target в текущем PATH выдаёт manual action и не создаёт ownership metadata.

## One-way state migration

Если нового `agent-toolchain` state нет, но известный legacy `opencode_setup` state содержит валидный manifest:

- `check` использует legacy state только для read-only диагностики;
- `apply` copytree в уникальный temporary path;
- копия manifest валидируется;
- temporary атомарно публикуется как новый state;
- legacy оригинал остаётся нетронутым;
- после появления нового state он становится единственным production state.

Уже существующий новый state не принимается автоматически: его root не должен быть symlink, он должен быть каталогом с валидным ownership manifest. Иначе `toolchainctl` fail closed и не усыновляет содержимое.

Это migration bridge для перехода двух машин, а не долгосрочный compatibility namespace.

## Retired interface

`setup_linux.sh` / `setup_windows.ps1` больше не выполняют reconciliation. На переходный период они оставлены только как hard tombstones, которые немедленно завершаются кодом 2 и указывают `bootstrap_*` + `toolchainctl`. После миграции последней legacy-машины их можно удалить физически.

## Следующие расширения

Следующий архитектурный шаг после завершения rename/migration двух машин:

1. выпуск проверяемых Windows/Linux артефактов `tunnelctl`, чтобы не требовать Go на клиенте;
2. `bundle` через изолированную runtime family.

Новые runtime families должны расширять общий ToolSpec/deployer и health/ownership contracts, а не создавать отдельные ad-hoc install scripts.
