# План работ agent-toolchain

Дата: 2026-09-22. План актуализирован после принятия issue #75; исходная очередь принята пользователем после инвентаризации issues.
Фактическое выполнение определяется по актуальным main, коду, tests/validators и CI.
Открытый PR не считается реализацией main. Перед каждым этапом перечитать его issue
и проверить относящиеся PR: параллельные диалоги могут изменить состояние.

[OpenCode и ssh_relay. Описание будущего продукта](opencode_relay_product_ru.md) — запуск программ и навык агента, разрешения, изоляция, обновления, результаты испытаний и открытые задачи.

## Первоочередная работа на Windows с 21 декабря 2026 года

Сократить число остановок при обычной разработке. Начать с проверки ревизий Git в действующем режиме OpenCode, параллельно с изоляцией проектов. Полная готовность служб и универсального инструмента для этого опыта не требуется. Порядок проверок доверия и допуска к рабочей установке сохраняется.

| Шаг | Задачи | Что предъявить |
|---|---|---|
| Исходный замер | [opencode_permissions №39](https://github.com/dilukhin/opencode_permissions/issues/39), [№179](https://github.com/dilukhin/agent-toolchain/issues/179) | Зафиксировать состав типовой работы до изменения правил. Для двух вариантов `rev-parse` различать каталог сеанса и копию после `-C`. Показать фактическое состояние профиля, результат операций и наблюдаемые вмешательства. |
| Чтение Git | [opencode_permissions №88](https://github.com/dilukhin/opencode_permissions/issues/88), [№181](https://github.com/dilukhin/agent-toolchain/issues/181), [№178](https://github.com/dilukhin/agent-toolchain/issues/178) | Проверить обе сверки ревизий и оба варианта статуса. Поставить проверенные правила через штатную обёртку. Проверить выбор операции агентом, однократное включение владельцем, повторный запуск и отзыв. |
| Чтение и диагностика Windows | [opencode_permissions №89](https://github.com/dilukhin/opencode_permissions/issues/89) | По оставшимся запросам расширить охват чтения, поиска, проверки путей и версий программ. Проверить защиту данных и границы проекта. |
| Сборка и тесты | [opencode_permissions №41](https://github.com/dilukhin/opencode_permissions/issues/41) | Для конкретного проекта раздельно проверить команды сборки, тестирования и статического анализа, их эффекты и отзыв доверия. Чтение Git этих прав не даёт. |
| Приёмка каждой поставки | [opencode_permissions №39](https://github.com/dilukhin/opencode_permissions/issues/39), [№179](https://github.com/dilukhin/agent-toolchain/issues/179), [№181](https://github.com/dilukhin/agent-toolchain/issues/181) | Повторить согласованную работу на целевой Windows с тем же результатом. Выделить долю каждой группы в общем сокращении и показать дополнительные запросы. Проверить отсутствие регрессий на Linux. |

Для первой поставки цель — минимум на 50% меньше видимых рутинных запросов на сопоставимой работе. Дальнейший ориентир — 80–90%. Для двух сверок ревизий после настройки нужны ноль запросов и правильные результаты. Никаких опасных автоматических разрешений и ручной перенастройки при каждом запуске. [Методика и ограничения](opencode_relay_product_ru.md#6-как-измерять-пользу) отделяют испытания от приёмки на рабочем компьютере.

## Очередь и текущая точка

| Этап | Issue | Результат | Состояние |
|---|---|---|---|
| 0 | #54, #53, #46, #28, #45, #29 | Закрыть дубликат; актуализировать остаток работы и зависимости | Выполнено: #54 закрыт как duplicate #53; описания остальных уточнены |
| 1 | [#58](https://github.com/dilukhin/agent-toolchain/issues/58) | Доставить правила Windows literal verifier и CLI preflight; проверить пример и обновление managed instructions | Выполнено: [PR #62](https://github.com/dilukhin/agent-toolchain/pull/62), merge 6b900b581a360ec5e8d0a9b2a3c55d9fd1be1737; Windows/Linux CI success |
| 2 | [#53](https://github.com/dilukhin/agent-toolchain/issues/53) | Проверить доступность опубликованного core/marker/entrypoint обычному пользователю | Выполнено: [PR #64](https://github.com/dilukhin/agent-toolchain/pull/64); Windows/Linux CI и реальный standard-user regression прошли |
| 3 | [#46](https://github.com/dilukhin/agent-toolchain/issues/46) | Завершить identity обычных команд, ранних ошибок и proxy-tools | Выполнено: [PR #65](https://github.com/dilukhin/agent-toolchain/pull/65), merge c068f057; Windows/Linux и обязательные проверки успешны |
| 4 | [#45](https://github.com/dilukhin/agent-toolchain/issues/45) | Реестр доверенных рабочих каталогов и read-only provider | Реализовано: явные add/update/remove/list, точный поставщик данных, атомарная запись и регрессии; Windows/Linux — обязательное условие слияния |
| 5 | [#75](https://github.com/dilukhin/agent-toolchain/issues/75) | Управляемая прямая маршрутизация OpenCode и semantic path ownership config | Выполнено: [PR #76](https://github.com/dilukhin/agent-toolchain/pull/76), merge d1bc6c831a5656ec31aa6d09a2188395a0f927f2; Windows/Linux, RouterAI ownership, MP-1/MP-2 — success |
| 6 | [#28](https://github.com/dilukhin/agent-toolchain/issues/28) | Operational alerts/staleness и anomaly guard RouterAI | После #75; status/observability уже реализованы PR #31 |
| 7 | [#29](https://github.com/dilukhin/agent-toolchain/issues/29) | Общая конфигурация, явные профили, локальные настройки и безопасная миграция | Дизайн и реализация после #28; routing policy #75 должна быть переносима в профиль |
| Отдельно | [#61](https://github.com/dilukhin/agent-toolchain/issues/61) | Явный Linux opt-in CLI P0, status/metrics/disable поверх существующего reconciler | Добавлена параллельным диалогом 2026-09-19; реализацию CLI согласовать по времени с изменениями toolchainctl |
| 8 | [#60](https://github.com/dilukhin/agent-toolchain/issues/60) | Готовность ScopedKB, затем добровольное подключение через ToolSpec | Readiness можно проверять независимо; установка отложена до доказанного контракта |

Это рабочая последовательность, не утверждение, что каждая предыдущая функция
технически необходима каждой следующей. Она сокращает пересечение изменений в
bootstrap, CLI, конфигурации и миграциях.

## Этап 2: доступность core (#53)

Реализация и ограничения: [проверка доступности core](core_access_validation_ru.md).
Следующий этап после приёмки и merge — #46. Повышенный запуск bootstrap больше
не сообщает успех проверки обычного пользователя; неизвестные ACL не исправляются.

1. Прочитать [документ ACL-инцидента](incidents/2026-09-12-managed-core-protected-acl-windows_ru.md),
   bootstrap_core.py, wrappers и tests/test_bootstrap_core_path.py.
2. В изолированном Windows окружении получить воспроизводимый сценарий публикации
   с последующим чтением и запуском обычным пользователем. Elevated-user read
   не доказывает доступ non-elevated пользователя.
3. Добавить минимальную проверку после публикации: файлы, marker, generated
   entrypoint и фактический запущенный core. Успех установки не объявляется,
   если проверка не пройдена.
4. Сохранить unknown != ours: не исправлять неизвестные ACL, не удалять чужой core,
   не использовать цикл overwrite/reset/repair.
5. Доказать positive/negative сценарии, повторную установку без изменений и Linux.
   Отсутствующие platform/integration проверки явно фиксировать.

Восстановление ACL на DIMA-HP не является доказанным исправлением installer.
Непосредственная причина отказа доступа известна; происхождение protected ACL
не установлено. Ветка fix/core-post-install-access-check на момент инвентаризации
не содержала собственных commits сверх main.

## Этап 3: диагностическая identity (#46)

Реализация: [контракт diagnostic identity](diagnostic_identity_ru.md).
Сохранены `toolchainctl --version` и semver `0.1.0`; общий модуль добавляет stderr
identity обычных команд и ранних ошибок. Proxy предоставляет `--wrapper-version`
и `--health-json`, сохраняя child `--version` и stdout. Чистый checkout проверяется
по Git blobs до публикации; self-update сохраняет exact-archive caller contract.
Не доказанный SHA остаётся local/dev. Proxy получает immutable snapshot provenance,
полный source SHA остаётся в metadata/manifest. Runtime не читает developer checkout.

Приёмка: общий regression runner и public proxy fixtures на Windows/Linux,
существующие #53, managed-helper, MP-1/MP-2 и RouterAI gates на финальном PR head.
После merge/read-back следующий этап — #45; реальные устройства/облако не изменяются.

## Этап 4: доверенные каталоги (#45)

Использовать действующие upstream документы:
- [producer contract](https://github.com/dilukhin/opencode_permissions/blob/main/docs/trusted_workspace_producer_contract_ru.md);
- [consumer contract](https://github.com/dilukhin/opencode_permissions/blob/main/docs/trusted_workspace_fact_design_ru.md).

Реализация и ограничения: [реестр доверенных каталогов](workspace_trust_ru.md).
Добавлены add/update/remove/list и поставщик данных без записи. Повторный exact add
с теми же scopes — no-op; дубли внутри registry — conflict; другие scopes требуют
explicit update. Изменившаяся object identity не сохраняет доверие автоматически.
Состояние должно иметь валидный manifest; чтение отсутствующего реестра ничего
не создаёт. Атомарная запись включает блокировку, проверку внешних изменений
и read-back. Consumer validator закреплён за upstream 7922d612, blob bd8ce9d1.
Приёмка включает Windows/Linux и существующие обязательные проверки проекта.

Первый trust-conditioned ALLOW — отдельный этап opencode_permissions после
приёмки producer, без скрытого расширения разрешений в этой задаче.

## Этап 5: маршрутизация OpenCode (#75)

Статус: выполнено в PR #76, merge `d1bc6c831a5656ec31aa6d09a2188395a0f927f2`.
Финальный head PR `f44123b70fde812bb6db819d69d1dae5ef29a5d7` прошёл Windows/Linux validation,
RouterAI generated ownership guard, MP-1 и MP-2. Issue #75 закрыта merge-операцией.

Текущая managed policy переводит глобальный `model`, `small_model` и известные
рабочие роли на прямой OpenAI/Codex provider. RouterAI provider/catalog/credential
reference сохраняются для явного выбора, но не являются неявным маршрутом
управляемых агентов.

Реализация заменила whole-file hash ownership OpenCode config на semantic path ownership:
manifest хранит evidence только принадлежащих JSON-путей, пользовательский drift вне ownership
не блокирует reconciliation, а изменение принадлежащего пути приводит к fail closed. Legacy `merged-json` и `merged-json-sibling-provider`
мигрируют только при точном совпадении записанного SHA; `--force` не усыновляет
неизвестный legacy drift.

Routing policy хранится декларативно, поэтому #29 позднее может перенести текущий набор
`terra/luna/sol/astra` в явный профиль без переписывания merge/ownership слоя.
Гарантия относится к глобальному config: project-local config и отдельные agent-файлы
не сканируются и не переписываются.

Проверено автоматическими regression/CI: fresh install, exact legacy migration, legacy drift conflict даже с
`--force`, пользовательское изменение вне owned path, managed-path conflict/repair,
сохранение неизвестных ролей и полей известных ролей, общий semantic target для
`check/apply/diff`, RouterAI credentials без чтения, повторный apply no-op,
Windows/Linux validation.

## Управление моделями OpenCode (#29, #82)

- P0 · 0.3.1. До завершения #28 выделить миграцию трёх полей в глобальном файле. Сохранять локальное значение `model` и локальный выбор для `agent.build.model` и `agent.plan.model`, включая отсутствие назначения роли. Подтверждённое управление остальными полями продолжается. Не менять тарифы и поставщиков.
- P1 · 0.3.2. Единая таблица рекомендаций разработчика для остальных ролей и `small_model`. Команды `models` и `models set`. Состояния — личный выбор, рекомендация разработчика, отсутствие назначения роли. Учесть источники OpenCode V2, варианты моделей и отдельные файлы агентов. Изменения разрешений и инструкций проверять отдельно.
- P1 · 0.3.3. При `updates refresh` и `update --apply` искать новые модели и сообщать о них один раз. Обнаружение само по себе не меняет назначений. Сохранять проверенные данные при сбое связи.
- P2 · 0.3.4. `models advise` по запросу показывает исполнителя, передаваемые данные и возможные расходы. Агент предлагает назначения. Применение только по явному выбору, с повторной проверкой исходного состояния. Реализация использует генерацию текста без инструментов и рабочего сеанса OpenCode. Одна замена подтверждается отдельно. Платные сравнительные испытания отдельно.
- P1 · 0.3.5. До установки пакетов OpenCode через npm проверять глобальную конфигурацию теми же правилами, что и при записи. При конфликте сохранять настройки и роли. После установки повторно проверять исходные данные.
- P2 · 0.4.0. Именованные профили, переносимость (#98), опыт использования. Общая графическая оболочка (#145) развивается отдельно.

## Этап 6: RouterAI (#28)

Два последовательных PR:
1. Единое идемпотентное operational уведомление failure/recovery и независимое
   обнаружение длительного отсутствия успешного полного refresh.
2. Проверка аномалий цен/числа моделей/массовой потери цен и компактный review report.

Использовать существующий status channel; observed_at не считать heartbeat.
Пороги обосновать историческими данными. Разделить warning и blocking.
Сохранить last-known-good, отсутствие timestamp-only commits в main/generated data,
удаление недоступных цен и cache-read semantics. Ограничение watchdog внутри
GitHub Actions при глобальной недоступности Actions документировать явно.

## Этап 7: профили (#29)

Сначала документ решений о слоях product/profile/local override, precedence,
ownership и миграции. Затем реализация на актуальном main.

Старая feature/config-profiles-29 содержит commit
83bbf5f136635c146fe7eebfd550ba1a895f5b6f; при инвентаризации отставала на 105 commits.
Это справочный материал, не готовый к merge changeset. Не переносить старые pins,
устаревшие RouterAI paths/guards или прежнее ownership глобального AGENTS.

Приёмка: fresh generic, явный авторский/иной профиль, отключённый RouterAI/tools,
локальный proxy endpoint, миграция доказанно managed состояния, сохранность
пользовательских настроек, check read-only и повторный apply no-op.

## Этап 8: ScopedKB (#60)

Readiness — самостоятельный результат: полезная возможность, packaging/data,
Python version, доступный источник, provenance, health и ownership.
Согласовать с [scopedkb#15](https://github.com/dilukhin/scopedkb/issues/15).
doctor/status без работающей требуемой функции не доказывают production readiness.

Подключение только после готовности и явного выбора компонента. Использовать
существующий ToolSpec/python-venv механизм. Не создавать общую writable KB,
не мигрировать пользовательские знания скрыто и не включать телеметрию.
Результат «подключение отложено» допустим; ложный healthy runtime — нет.

## Новая задача MP-3 (#61)

[#61](https://github.com/dilukhin/agent-toolchain/issues/61) создана параллельным
диалогом после исходной инвентаризации. Она добавляет явный Linux opt-in интерфейс
P0: enable/status/metrics/disable поверх существующего pilot reconciler.
Workspace trust #45 в неё не входит. Обычный apply/update не активирует pilot;
реальное включение на пользовательской машине остаётся отдельной задачей.

Сначала короткий дизайн CLI, immutable bundle, canonical paths, effective layers,
version drift при disable и семантики агрегированных метрик; затем fixtures и
существующие MP-1/MP-2 gates для нового кода. Уже выполненный MP-2 с метриками
не повторять только из-за старого closure-документа. Доказательства upstream
и точная проверенная пара перечислены в issue и перед реализацией проверяются заново.

Дизайн можно вести отдельно сейчас; реализацию изменений toolchainctl выполнять
последовательно с #46/#45, согласовав порядок с ведущим MP-3 диалогом. #61 не
является разрешением автоматически включать P0, менять policy ALLOW или YC guard.

## Отдельная очередь и параллельность

- [PR #34](https://github.com/dilukhin/agent-toolchain/pull/34) — отдельно проверить
  данные каталога и состояние проверок. При инвентаризации ручной Windows/Linux
  run для 97769bbefaec29dfd1514570c2a6fa28d51d2f88 был success, PR-event проверки —
  action_required. Это не доказательство полной готовности к merge.
- #53 и #46 реализовать последовательно из-за общего bootstrap/identity слоя.
- #28 и #29 реализовать последовательно из-за RouterAI/config/migration.
- Readiness #60 можно вести независимо от основной очереди.
- Новые непересекающиеся проверки допустимы параллельно; незамерженную реализацию
  другой ветки не принимать за production contract.

## Завершение этапа

Implementation → targeted checks → итоговый diff → PR → review/CI → исправления
→ merge → GitHub read-back → обновление issue и этого плана.

Windows/Linux — first-class. Реальные устройства/облако не изменять без
относящейся к ним отдельной задачи. При недоступной проверке подготовить точное
ограниченное задание и не объявлять соответствующий сценарий подтверждённым.
