# agent-toolchain

`agent-toolchain` — кроссплатформенный Windows/Linux bootstrap и идемпотентный reconciler рабочего окружения OpenCode и связанных CLI-инструментов.

Основной установленный интерфейс — `toolchainctl`. Репозиторий нужен для bootstrap/разработки, но production-команды и skills не должны зависеть от состояния developer checkout.

## Быстрый старт

Bootstrap выполняется один раз для первоначальной установки управляющего core.

Linux:

```bash
./bootstrap_linux.sh
toolchainctl check
toolchainctl apply
toolchainctl check
```

Для чистой Ubuntu/Debian при отсутствии системных prerequisites можно явно разрешить их установку:

```bash
toolchainctl apply --install-needed
```

С версии 0.3.9 перед установкой зависимостей команда проверяет реестр инструментов, назначения моделей и состояние установки. Если существующий каталог состояния не имеет корректного файла `manifest.json`, команда остановится до запроса прав. Проверьте путь и происхождение каталога. Не создавайте пустой файл вместо утраченных сведений о владении.

Флаг устанавливает только заранее разрешённый набор недостающих пакетов через `apt-get` (включая `ca-certificates`, `curl`, `wget`, `git`, `openssh-client`, `python3-venv`, `tar`, `gzip`, `unzip` и при необходимости `golang-go`), повторно проверяет `venv/ensurepip` и Go 1.22+, а при отсутствии OpenCode устанавливает OpenCode v2 официальным установщиком. Без этого флага `apply` не устанавливает системные пакеты.

Запускайте команду **без** `sudo`: `toolchainctl apply --install-needed`. Если системные пакеты действительно нужны, toolchain сам один раз выполнит интерактивный `sudo -v`, после чего все вызовы `apt-get` идут как `sudo -n apt-get ...` без скрытых повторных запросов пароля. Запуск `sudo toolchainctl apply --install-needed` блокируется, чтобы пользовательские OpenCode/config/runtime не создавались от `root`.

Windows:

```powershell
.\bootstrap_windows.ps1
toolchainctl check
toolchainctl apply
toolchainctl check
```

После первоначальной установки свежий управляющий core можно получать без обновления developer checkout:

```text
toolchainctl update
toolchainctl apply
```

или одной командой:

```text
toolchainctl update --apply
```

`bootstrap_*` использует базовый Python 3.10+ и стандартную библиотеку. Для доказательства source SHA чистого checkout bootstrap дополнительно читает локальный Git; без доказанного SHA установка получает обозначение `local`. Установленному core Git для определения версии не нужен. Общий bootstrap `venv` больше не создаётся. Python helper tools получают собственные изолированные runtimes.

Запуск `bootstrap_linux.sh`, `bootstrap_windows.ps1` или `bootstrap_core.py` без аргументов устанавливает или обновляет управляющее ядро. `--help` и `-h` выводят справку без записи файлов. Другие аргументы и сочетания завершаются ошибкой до установки.

Старые `setup_linux.sh` и `setup_windows.ps1` больше не являются интерфейсом: они являются hard tombstones, всегда завершаются ошибкой и только указывают перейти на `bootstrap_*` + `toolchainctl`.

## Команды

```text
toolchainctl --version       показать версию и build identity запущенного core
toolchainctl profile check --profile generic  проверить состав профиля без применения
toolchainctl check           read-only диагностика target state
toolchainctl apply           привести управляемое состояние к target state
toolchainctl diff opencode-config  показать read-only managed-target diff OpenCode config с редактированием чувствительных значений
toolchainctl models            показать глобальные назначения и рекомендации без сети
toolchainctl models set <роль> <выбор>  изменить одно назначение
toolchainctl models advise     запросить совет основной модели с подтверждением расходов
toolchainctl agents inspect    показать read-only inventory источников определений OpenCode agents без вывода prompt/description/permission patterns
toolchainctl agents adopt-model <role> --expected-sha <sha256>  принять ownership только поля model существующего Markdown-agent
toolchainctl adopt opencode-config --expected-sha <sha256>  явно принять проверенный legacy-drift payload как базу semantic ownership
toolchainctl update          обновить установленный управляющий core из актуального main
toolchainctl update --apply  обновить core и затем применить новый target state
```

С версии 0.3.8 можно [проверить профиль установки](docs/configuration_profiles_ru.md) без записи и сети. Выбор в `profile check` действует только для просмотра. Обычные `check`, `apply` и `update --apply` пока используют прежний набор настроек.

`--version` использует semantic version управляющего core `0.3.9` и идентичность именно запущенного установленного payload. Для production core с доказанным `source_ref` формат — `toolchainctl 0.3.9.<8hex>`, где `<8hex>` — первые восемь символов полного source SHA из managed-core marker. Локально опубликованный core без доказанного Git SHA явно помечается четвёртой частью `local-<fingerprint8>` (либо `dev` без marker), поэтому версия не подменяется текущим checkout или удалённым `main`.

Обычные `check`/`apply`/`updates`/`update` и ранние ошибки оставляют identity один раз в stderr. Для `opencode-proxied` и `codex-proxied` собственная версия доступна через `--wrapper-version`, структурированные метаданные — через `--health-json`; `--version` по-прежнему передаётся дочернему CLI. [Контракт диагностической identity и provenance](docs/diagnostic_identity_ru.md).

После установки строка `защита opencode` в отчёте `toolchainctl check` показывает, куда ведёт команда. При активной защите запускайте `opencode -s <идентификатор>` прямо из строки Continue. Обёртка проверяет SOCKS5 до запуска OpenCode, включая запрос версии. При недоступном прокси команда завершается с кодом 78.

Защита распознаёт одну внешнюю установку OpenCode 2 из npm (`@opencode/cli`) или из `~/.opencode/bin`. Для интерактивного сеанса и поддерживаемых подкоманд она использует частный сервер. Выбор стороннего сервера, управление фоновой службой, неизвестная установка и несколько исполняемых файлов требуют отдельной проверки. Пользовательские файлы сохраняются.

Для отдельного native-файла сверяется SHA-256 с эталоном официального релиза, в том числе когда `~/.opencode` указывает на другой том. Это правило действует и для `opencode-proxied`. В этой версии известны Linux x64 2.3.1, 2.3.2, 2.4.2 и 2.4.6 и Windows x64 2.4.2 и 2.4.6. Неизвестный native-файл не запускается даже для запроса версии и не заменяется. Для других сборок можно использовать поддерживаемую npm-установку.

Для npm запись о принятом bin и резервная копия по SHA-256 размещаются **рядом с `node_modules`**, в `.agent-toolchain-opencode`, вне заменяемого дерева пакета. В самом пакете хранится исполняемая копия рядом с относительными импортами JS. При первой установке toolchain записывает выбранный npm prefix и точную версию в `fresh-install.json`, устанавливает пакет без `postinstall` и публикует штатные команды только после проверки guard.

Если первая установка прервалась или платформенная зависимость была недоступна, восстановите доступ к реестру и повторите `toolchainctl apply` с тем же npm prefix. До первой записи защиты `apply` сверяет распакованные файлы с отдельной копией записанной версии из npm, даже если `latest` изменился. Изменённый файл сохраняется: `apply` указывает его путь и останавливается до публикации команды. Если файлы пакета только отсутствуют, `apply` восстанавливает их без запуска `postinstall`. После успешной публикации временная запись удаляется.

Обёртка готовится в `.agent-toolchain-opencode`, вне дерева npm-пакета, на той же файловой системе, что и его `bin`. Если после сбоя прежней версии внутри `bin` остался `.agent-toolchain-stage-*`, дождитесь завершения установщиков, проверьте содержимое и перенесите конкретный каталог за пределы пакета перед повторным `apply`. Одно имя каталога не подтверждает, что его можно удалить.

Если каталог команд npm не входит в PATH текущей оболочки, `check` проверяет установленный пакет и guard по записи установки. Строка `OpenCode PATH` отдельно показывает путь, по которому можно вызвать защищённую команду.

`update --apply` устанавливает guard и по старому пути подтверждённой пользовательской установки: `~/.opencode/bin/opencode[.exe]` либо файл `bin.opencode` пакета npm. Штатные `.cmd` и `.ps1` npm вызывают этот же файл. Поэтому следующий запуск из уже открытого терминала, в том числе по закэшированному Bash пути, проходит через guard без изменения PATH. Работающий экземпляр OpenCode при этом не переключается. Отдельные копии программы, пользовательские функции и явный запуск сохранённого backend находятся вне этой защиты.

При смене Python, расположения core или версии обёртки `toolchainctl apply` перевыпускает известный guard. Исходная программа остаётся рядом в `.agent-toolchain-backend-<имя>`. Незавершённый `apply` можно повторить: запись `.agent-toolchain-<имя>.json` хранит хеши цели и разрешённого исходного файла. Не удаляйте её и сохранённый backend вручную.

**После переустановки OpenCode через npm или установщик производителя:** выполните `toolchainctl check`. Если bin перезаписан, прямой вызов этого пути уже обходит guard. Не запускайте его для проверки версии. Проверьте происхождение файла и его SHA-256, затем выполните `toolchainctl adopt opencode-backend --expected-sha <проверенный-SHA-256>` и повторите `toolchainctl check`. Команда откажется, если файл успел измениться, прежний backend повреждён или нет записи установки. Новый backend сохраняется рядом под именем `.agent-toolchain-<SHA-256>-<имя>`; прежний не удаляется. После прерывания принятия достаточно обычного `apply`, если на диске остались подтверждённые байты.

`check`, `apply` и `adopt` полностью сверяют SHA-256 backend. При запуске guard использует результат последней полной проверки, только если совпадают устройство, идентификатор файла, размер, время записи и время изменения метаданных (в Windows — NT ChangeTime). Иначе SHA-256 вычисляется заново. Это защита штатного запуска в пользовательской установке, а не граница прав против пользователя, способного менять и бинарник, и запись ownership.

При публикации Linux обменивает имена через `renameat2(RENAME_EXCHANGE)`, а Windows использует `ReplaceFileW` с резервным именем. Установщик сверяет именно вытесненный файл. Если его одновременно заменил производитель, версия производителя сохраняется, а `apply` сообщает конфликт. При нескольких конкурирующих записях сообщение указывает оставшиеся файлы для ручной проверки. Если Windows запрещает замену, Restart Manager по возможности показывает приложения и PID, использующие файл. Сохраните работу, закройте их и повторите `toolchainctl update --apply`. Повышение прав не снимает блокировку файла.

В 0.3.3 доступный выпуск OpenCode 2 в npm выводится как справочная информация. Для сохранения настроек моделей обновлять OpenCode не требуется. Наличие версии в каталоге не подтверждает совместимость с защитой запуска и профилем проекта.

**Обновление самого OpenCode.** Защищённый backend запускается с другим именем: встроенное автообновление и автоматическое определение метода для `opencode-proxied upgrade` ненадёжны. `toolchainctl update` обновляет toolchain, а не произвольную установленную версию OpenCode. Выберите способ по фактической установке:

- **Native:** для поддерживаемого релиза, например 2.4.6, явно укажите метод: `opencode-proxied upgrade 2.4.6 --method curl` (в Windows нужен Git Bash для официального установщика). Затем `toolchainctl check`, проверьте SHA-256 по официальному релизу и выполните предложенный `toolchainctl adopt opencode-backend --expected-sha …`.
- **npm:** обновляйте именно тот global prefix, который владеет пакетом, а не автоматически выбранный встроенным updater. Пример: `npm install --global --prefix "<prefix>" --ignore-scripts --include=optional @opencode/cli@2.4.6`. У официального пакета в этот момент в `bin.opencode` лежит **заглушка**, а не программа. В оболочке с этим npm bin в PATH запустите `toolchainctl check`: он укажет SHA-256 платформенного файла из optionalDependency. Сверьте его с доверенным релизом, затем выполните `toolchainctl adopt opencode-backend --expected-sha <проверенный-SHA-256>` и `toolchainctl check`. Принимаются байты платформенного файла, а по пути заглушки публикуется guard. Если метаданные успели обновиться, но на месте bin ещё старый guard, переустановите точную версию без скриптов (при необходимости сначала `npm uninstall --global --ignore-scripts --prefix "<prefix>" @opencode/cli`), а не принимайте хеш guard.

Для публикации нужны запись в каталог установки и поддержка жёстких ссылок (FAT/exFAT и некоторые сетевые тома не подходят). Нативный Windows-launcher требует совместимой PE-заглушки `pip._vendor.distlib` для архитектуры установленного Python. Собранный `.exe` не наследует подпись производителя: SmartScreen, EDR или политика подписанных программ могут блокировать его. При такой политике требуется разрешённый организацией launcher; отключать защиту для установки не следует.

`check` не создаёт state/runtime/skills, не выполняет package install, clone/pull, chmod или backup. `apply` меняет только доказанно управляемые ресурсы. Неизвестное содержимое не усыновляется автоматически.

`toolchainctl agents inspect [--project PATH] [--json]` также строго read-only и не обращается к сети: он перечисляет известные global/custom/project/inline/system-managed config layers и Markdown-agent sources, показывает только безопасные metadata (`model`, `mode`, наличие `description`/prompt/permission/tools`, path/hash) и отмечает коллизии имён. Содержимое prompt/description, permission patterns и inline config не выводятся; remote organizational config и фактический runtime merge остаются отдельными источниками evidence.

### Проверка версий OpenCode и Codex

`toolchainctl updates refresh` отдельно проверяет каталог моделей и версии самих программ. Если в каталоге нет новых версий моделей, сообщение о них не повторяется. Результаты можно посмотреть командами `toolchainctl models` и `toolchainctl updates show`.

С версии 0.3.6 запросы к npm для OpenCode и Codex выполняются одновременно. На каждый процесс отводится до 30 секунд. При ошибке `latest=unknown` означает, что текущую версию в реестре подтвердить не удалось. При наличии предыдущей успешной проверки того же пакета и установленной версии её результат и дата выводятся отдельно. Если сбой повторяется, для установки OpenCode 2 и Codex через npm проверьте `npm view @opencode/cli version --json` и `npm view @openai/codex version --json` в том же терминале.

### Проверка перед установкой пакетов OpenCode

С версии 0.3.5 обычный `apply` проверяет глобальный `opencode.jsonc` до установки пакетов через npm и записи ролей. При конфликте откройте `toolchainctl diff opencode-config`, проверьте спорные поля и повторите `toolchainctl apply` после исправления. Личный выбор моделей и отсутствие отдельных назначений этому не мешают. Для конфигурации нужен обычный файл. Символическая ссылка требует ручной проверки.

Если при установке пакетов возникла ошибка или изменились конфигурация, манифест либо наличие файла ключа, дальнейшая запись настроек останавливается. Выполните `toolchainctl check`. Уже выполненные действия npm не откатываются. Обновление самого ядра, подготовка зависимостей по явному запросу и отдельная установка управляемых инструментов могут завершиться раньше этой проверки.

### Выбор моделей OpenCode

В 0.3.2 `toolchainctl models` показывает модель, рекомендацию из установленного выпуска и способ выбора для каждой роли. Команда работает без сети. Значения относятся к глобальным файлам. Фактический выбор зависит также от проекта, внешних источников и сеанса.

```text
toolchainctl models
toolchainctl models set default openai/gpt-6.2-sol
toolchainctl models set plan openai/gpt-6.3-astra
toolchainctl models set build inherit
toolchainctl models set plan recommended
```

Идентификаторы в примере условны. Команда проверяет формат и не обращается к поставщику. Проверьте доступность и стоимость модели до назначения. Для ролей можно добавить вариант, например `#high`. Для `default` и `small_model` требуется явное значение без варианта либо `recommended`.

- Конкретное значение закрепляет модель, даже если она сейчас совпадает с рекомендацией.
- `inherit` снимает отдельное назначение роли. Выбор остаётся за OpenCode.
- `recommended` сразу применяет рекомендацию установленного выпуска и разрешает дальнейшее обновление этой роли через `update --apply`.

Выпуск 0.3.1 разрешил личные изменения основной модели, `build` и `plan`. В 0.3.2 это правило охватывает все поставляемые назначения. При прямой правке на диске установщик определяет изменение относительно предыдущей записи. Для закрепления уже совпадающей модели используйте `models set`. Смена модели не меняет права.

Для глобальных настроек требуются проверенные записи об установке. При нескольких источниках одной роли, определении в `agents` V2 или необходимости переписать JSONC с комментариями команда сохраняет исходные данные и сообщает ограничение. Для диагностики есть `toolchainctl agents inspect`. В поставляемых файлах Markdown проверяется всё содержимое за исключением строки модели. Неоднозначные изменения требуют проверки. В пользовательских файлах с явно принятым полем `model` сохраняется ручная замена корректного значения. Эти файлы редактируются отдельно.

Рекомендации разработчика задаются в `config_data.json` в разделе `config_defaults`. При подготовке глобального JSON и файлов Markdown установщик использует соответственно `agent_models` и `markdown_models`. Каталог RouterAI не задаёт назначения.

Общий `--force` не отменяет личные настройки. При переходе с `semantic-paths-v1` установщик записывает исключения в `local_model_paths` формата `semantic-paths-v2` только при их наличии. Если других изменений нет, байты JSONC сохраняются. Для возврата к предыдущему ядру потребуется совместимая резервная копия состояния и конфигурации. Не удаляйте манифест.

#### Совет по назначению моделей

В версии 0.3.4 команда `toolchainctl models advise` предлагает оценить новые версии для отдельных ролей. Её запускают вручную в терминале. Обычное обновление, просмотр моделей и проверка каталога никогда не запускают анализ.

1. Если список старше суток, выполните `toolchainctl updates refresh`. Основная модель должна присутствовать в списке. Поддерживаются те же семейства GPT, что и при обнаружении новых версий.
2. Утилита покажет исполнителя и пары моделей для сравнения. Варианты подбираются внутри семейства только для назначений, которыми управляет разработчик. Роли с личным выбором, отсутствующим назначением, отдельным вариантом или конкурирующими источниками исключаются. Если вариантов нет, запроса не будет.
3. Подтвердите отправку, только если согласны с возможными расходами. По умолчанию ответ отрицательный. Цена и доступ по подписке неизвестны. Утилита отправляет одно задание. OpenCode может повторить запрос при сетевой ошибке. Если ответ потерян, деньги уже могли быть списаны.
4. Модель может предложить до трёх замен или сохранить все назначения. Нажмите Enter, чтобы оставить всё как есть. Номер одного предложения закрепит указанный выбор через ту же проверку и запись, что в `models set`. Для возврата к рекомендациям используйте `toolchainctl models set <роль> recommended`.

Например, при появлении новой Astra и личной основной Sol можно получить предложение для `astra-reviewer`. Утилита не переносит номер версии между семействами. Совет модели не заменяет сравнительных испытаний.

Проверено на OpenCode 2.4.2 и 2.4.6. Через проверенный исполняемый файл и штатный прокси запускается временный локальный сервер. [Метод генерации текста OpenCode](https://github.com/anomalyco/opencode/blob/v2.4.6/packages/protocol/src/groups/generate.ts) использует глобального поставщика и его обычную авторизацию. В задание входят фиксированная инструкция, имена ролей и идентификаторы моделей. Инструменты агента, рабочий сеанс и содержимое файлов проекта не используются. Сторонние модули в списке сервера, переопределение конфигурации через `OPENCODE_CONFIG` или `OPENCODE_CONFIG_CONTENT`, неизвестная версия или отказ прокси останавливают анализ. Используйте доверенную установку OpenCode, поскольку глобальные модули загружаются при старте самого сервера.

Ответ принимается только в заданном формате для показанных пар. Утилита не выполняет текст ответа. Изменения конфигурации, манифеста, файлов проверяемых ролей или каталога во время анализа требуют повторной проверки. Если в JSONC есть комментарии, автоматическая правка этого файла по-прежнему ограничена.

#### Обнаружение версий

`toolchainctl updates refresh` и успешный `toolchainctl update --apply`, запущенный из 0.3.3 или новее, запрашивают список моделей у проверенной установки OpenCode V2. При первом переходе со старого ядра для немедленной проверки используйте `toolchainctl updates refresh`. Обычные `models`, `updates show`, `check` и `apply` этот запрос не запускают.

Проверка выполняется из временного каталога через штатный прокси с параметрами `--standalone models`. OpenCode загружает свои глобальные плагины. Toolchain не отправляет задания моделям и не открывает рабочий проект. Если нет прокси, не подтверждён исполняемый файл или отсутствуют данные, предыдущий список сохраняется. Сбой этой проверки не отменяет успешного обновления.

Первая версия сравнивает числовые версии внутри семейств OpenAI GPT Sol, Luna, Astra и Terra, назначенных в рекомендациях выпуска. Например, 6.10 новее 6.9. Смена семейства по номеру не предлагается. Новинку показываем один раз. В `toolchainctl models` остаются дата сохранённого списка и варианты новее рекомендованных. Каталог отражает вывод OpenCode на этой машине. Он не подтверждает доступ по подписке, цену и качество. Обнаружение новинки не вызывает автоматическую смену модели.

`toolchainctl diff opencode-config` показывает сохраняемые назначения и оставшиеся расхождения без записи. Удаление файла, всей секции `agent` или ранее управляемой основной модели, неверные типы, неоднозначный JSON и изменение управляемых разрешений требуют проверки. Для старого учёта целого файла по-прежнему требуется подтверждение расхождений по SHA-256.

`toolchainctl workspace-trust add|update|remove|list` управляет явным постоянным доверием к точному рабочему каталогу для `build`, `test`, `static_check`, `git_read`. Например: `toolchainctl workspace-trust add /absolute/project --scope build --scope test`. `list` читает реестр без изменений; другие команды требуют уже подготовленное через `apply` состояние. Текущие разрешения OpenCode эта возможность не расширяет: подключение к политике проходит отдельную приёмку в `opencode_permissions`. [Команды, хранение и границы доверия](docs/workspace_trust_ru.md).

`update` запрашивает точный SHA актуального `dilukhin/agent-toolchain@main`, скачивает архив именно этого SHA и публикует его штатным bootstrap-механизмом. Перед заменой повторно проверяется ownership и fingerprint фактического установленного core; локально изменённый или неизвестный core сохраняется и блокирует автоматическое обновление. Developer checkout при этом не читается и не изменяется.

Состояния отчёта:

- `up-to-date` — состояние уже было целевым до текущего запуска;
- `configured` — текущий apply успешно изменил управляемый ресурс;
- `missing` / `outdated` — диагностическое состояние, которое apply может исправить;
- `modified/conflict` / `failed` — автоматическое продолжение небезопасно или действие не прошло;
- `info` / `skipped` — нейтральная информация.

## Runtime и state

Linux:

```text
core:          ${XDG_DATA_HOME:-~/.local/share}/agent-toolchain/core
managed tools: ${XDG_DATA_HOME:-~/.local/share}/agent-toolchain/tools/...
public bin:    ~/.local/bin
state:         ${XDG_STATE_HOME:-~/.local/state}/agent-toolchain
```

Windows:

```text
core:          %LOCALAPPDATA%\agent-toolchain\core
managed tools: %LOCALAPPDATA%\agent-toolchain\tools\...
public bin:    %LOCALAPPDATA%\agent-toolchain\bin
state:         %LOCALAPPDATA%\agent-toolchain\state
```

Пути можно переопределять тестовыми/служебными переменными `AGENT_TOOLCHAIN_DATA_DIR`, `AGENT_TOOLCHAIN_BIN_DIR`, `AGENT_TOOLCHAIN_STATE_DIR`.

Bootstrap публикует core атомарно из staging-каталога и создаёт стабильный `toolchainctl`. Существующий core или entrypoint принимается только при точном ownership marker. Повторный bootstrap с теми же fingerprint и source_ref является no-op; при обновлении payload или provenance предыдущий доказанно управляемый core сохраняется как backup.

## Managed CLI tools

Через ToolSpec управляются Python CLI, встроенные proxy-tools и `tunnelctl`:

| Tool | Production command | Production source | Runtime |
|---|---|---|---|
| `ssh_relay` | `ssh_relay` | `main` (`follow-branch`) | отдельный non-editable Python venv |
| `agent-safe` | `safe` | `master` (`follow-branch`) | отдельный non-editable Python venv |
| `tunnelctl` | `tunnelctl` | `main` (`follow-branch`) | собранный из исходников Go binary |
| `proxy-tools` | `opencode`, `opencode-proxied`, `codex-proxied` | текущий core | встроенный runtime |

Для всех отдельных собственных Git-инструментов (`ssh_relay/main`, `agent-safe/master`, `tunnelctl/main`) действует `follow-branch`: во время `toolchainctl update --apply` определяется текущий HEAD рабочей ветки каждого репозитория и фиксируется точный SHA для установки. Обновление выполняется только по явной команде, не в фоне. Если ветку не удалось подтвердить, изменения установленных инструментов не выполняются. Новые runtime публикуются отдельно от прежних и проходят штатные проверки перед переключением. Работающие процессы `ssh_relay` и туннели `tunnelctl` автоматически не перезапускаются.

Если запрос Git к GitHub не завершился за 15 секунд, `toolchainctl check` показывает `failed` для источника конкретной утилиты. Проверка утилиты и связанных навыков пропускается. Остальные доступные инструменты проверяются независимо. В итоге сообщается о неполной проверке, код возврата — 2. Повторите `toolchainctl check`. При успешном повторе дополнительных действий из-за тайм-аута не требуется. Если сбой повторяется, проверьте доступ Git к GitHub.

Для `apply` неподтверждённая ветка останавливает установку всего набора управляемых инструментов до изменения PATH, программ и навыков. При `update --apply` само ядро к этому моменту уже может быть обновлено. После восстановления доступа повторите `toolchainctl apply`.

В начале одного reconciliation-run production branch разрешается ровно один раз в точный 40-hex commit SHA. Этот SHA становится immutable execution identity для runtime и принадлежащих tool skills. Если branch изменился после resolution, новый commit относится к следующему запуску.

Установка Python tool выполняется из `repo@exact-commit`, а не из `~/projects/...`. Health запускается из установленного runtime. Для `ssh_relay` это в том числе `ssh_relay doctor`, который реально импортирует `paramiko`, не выполняя SSH/network соединение.

Developer checkouts `~/projects/ssh_relay` и `~/projects/agent-safe` могут существовать, быть dirty или вообще отсутствовать: это не должно менять production runtime.

`tunnelctl` собирается из временной чистой копии SHA, однократно полученного из `tunnelctl/main`, и публикуется как отдельный versioned binary. Для первого `apply` нужны Git, Go 1.22+ и OpenSSH client; они не устанавливаются автоматически. Проверка выполняет `tunnelctl --version` из установленного binary и `ssh -V`, не запускает туннель и не меняет его автозапуск. Изменение уже запущенного процесса не производится; запуск и переключение управляются отдельными командами `tunnelctl`.

### Skills из того же exact ref

`ssh-relay`, `recovery-mode`, `risk-gate`, `safe-cli`, `unknown-system-safety` получают source из того же exact commit, что соответствующий runtime:

```text
ToolSpec repo@ref
  ├─ package → isolated runtime
  └─ SKILL.md → owned exact-ref skill bundle → ~/.agents/skills/<name>/SKILL.md
```

Для получения skill используется временный clean checkout exact SHA; фактический `HEAD` проверяется до публикации. В ownership manifest source label содержит точный tool/ref/path. Tracking checkout пользователя не является authoritative production source.

## PATH

Linux target public bin — `~/.local/bin`. `agent-toolchain` не редактирует неизвестные shell startup-файлы автоматически: если каталог отсутствует в текущем `PATH`, выводится manual action.

Windows target — `%LOCALAPPDATA%\agent-toolchain\bin`. `toolchainctl apply` может добавить этот каталог в user PATH без перестановки/удаления других entries и записывает ownership в `managed_path_entries`. Уже существующий совпадающий PATH entry используется, но не объявляется принадлежащим `agent-toolchain` задним числом.

Чужой `ssh_relay`, `safe` или `toolchainctl` в целевом public path не перезаписывается. Shadowing через PATH диагностируется отдельно.

## Ownership manifest и one-way миграция

Manifest schema 2 содержит:

```json
{
  "schema": 2,
  "managed_files": {},
  "credentials": {},
  "managed_tools": {},
  "managed_path_entries": {}
}
```

Для перехода с прежнего `opencode_setup` действует одноразовая миграция:

1. если новый state уже существует — используется только он;
2. если нового state нет, но есть известный legacy state с валидным manifest, `toolchainctl check` читает его без записи;
3. первый `toolchainctl apply` копирует legacy state во временный каталог, валидирует копию и атомарно публикует новый `agent-toolchain` state;
4. исходный legacy state остаётся неизменённым как inactive backup до отдельного cleanup;
5. неизвестный legacy-каталог без доказанного manifest не усыновляется.

Это one-way migration, а не compatibility mode: после появления нового state production reconciliation работает с namespace `agent-toolchain`.

## OpenCode config, credentials и global instructions

`toolchainctl` сохраняет ранее реализованные безопасные политики OpenCode:

- текущая managed routing policy использует прямой OpenAI/Codex provider: глобальный `model=openai/gpt-6-sol`, `small_model=openai/gpt-6-luna`; `general/build/plan` и `sol-specialist` используют Sol, `explore/luna/luna-safe-worker` — Luna, `astra-reviewer` — Astra;
- `explore` получает managed read-only policy без shell/web/edit/task; новые `docs-researcher`, `code-reviewer`, `evidence-auditor`, `code-worker`, `test-runner` публикуются отдельными owned Markdown-agent resources и не перезаписывают одноимённый чужой файл;
- для существующих `luna`, `luna-safe-worker`, `sol-specialist`, `astra-reviewer` prompt/description/permission остаются user-owned; после exact-SHA `agents adopt-model` toolchain владеет только frontmatter `model`, поэтому будущая смена модели не перезаписывает остальной файл;
- RouterAI provider и каталог сохраняются для явного выбора, но не используются ни одним управляемым глобальным маршрутом или управляемой рабочей ролью; ссылка на управляемый ключ добавляется только при наличии файла;
- `~/.config/opencode/opencode.jsonc` изменяется семантическим merge только когда это безопасно; для routing и других стабильных managed fields manifest хранит evidence конкретных JSON-путей, поэтому изменение пользовательского поля вне ownership не делает весь config конфликтным;
- прежний whole-file `merged-json` ownership мигрирует в semantic paths только при точном совпадении записанного SHA; неизвестный drift не усыновляется даже через `--force`;
- если legacy whole-file SHA уже разошёлся, автоматическая миграция остаётся fail-closed; после `toolchainctl diff opencode-config` пользователь может явно подтвердить конкретный текущий payload командой `toolchainctl adopt opencode-config --expected-sha <current-sha256>`. Команда проверяет exact SHA, делает backup, сохраняет неизвестные поля и отличающиеся routing overrides, а ownership записывает только для известных semantic paths;
- пользовательские неизвестные поля/models и неизвестные роли сохраняются; JSON policy управляет только явно перечисленными semantic agent fields, а существующие Markdown agents получают ownership только frontmatter `model` после exact-SHA adoption; prompt/description/permission не усыновляются;
- project-local OpenCode config и отдельные пользовательские agent-файлы могут иметь более высокий приоритет; agent-toolchain не сканирует и не переписывает произвольные проекты;
- JSONC с форматированием, которое нельзя сохранить безопасно, даёт conflict;
- `AGENTS.md` использует управляемый блок и не забирает произвольный пользовательский текст;
- неизвестные global skills не удаляются.

Fresh-install RouterAI credential path:

```text
Linux:   ~/.config/opencode/credentials/routerai-api-key.txt
Windows: %USERPROFILE%\.config\opencode\credentials\routerai-api-key.txt
```

Если управляемого ключа ещё нет, конфигурация не ссылается на отсутствующий файл: OpenCode запускается, а использование RouterAI ожидает настройки настоящего ключа. Повторный `apply` добавит ссылку после появления файла. Ранее созданную ссылку на отсутствующий управляемый файл `apply` убирает только при точном совпадении конфигурации с записанным SHA-256; изменённые и внешние ссылки сохраняются.

Если существующий config уже ссылается на другой `{file:...}`, этот путь считается фактическим и сохраняется. Содержимое external credential не читается и не печатается. Fake/placeholder key для fresh install не создаётся. Linux-файл, которым toolchain доказанно управляет, получает mode `0600` без изменения байтов.

### Каталог моделей RouterAI

Объективные сведения о моделях RouterAI, включая цены, обновляются отдельным ежедневным GitHub Actions-процессом из публичного API и проходят через PR/CI перед попаданием в `main`. Роли моделей (`основная`, `архитектор`, `код/агент` и т. п.) остаются ручной политикой и автоматически не выбираются.

После появления свежего снимка в `main` клиент получает его через `toolchainctl update` и применяет новые известные управляемые подписи через `toolchainctl apply`. Пользовательские нестандартные названия моделей сохраняются.

Подробности: [`docs/routerai_catalog_updates_ru.md`](docs/routerai_catalog_updates_ru.md), [`setup_instructions.md`](setup_instructions.md) и [`docs/software_ownership_policy_ru.md`](docs/software_ownership_policy_ru.md).

## BMAD

BMAD остаётся project-local и устанавливается отдельно:

Linux:

```bash
./install_bmad_linux.sh /path/to/project
```

Windows:

```powershell
.\install_bmad_windows.ps1 C:\path\to\project
```

Текущий pin хранится в `config_data.json`; installer проверяет prerequisites, npm integrity и post-install contract.

## Что пока не реализовано

Python managed-tool deployer поддерживает `git + python-venv` с policy `follow-branch` и `pinned-tested`; Go binary deployer принимает точный SHA `tunnelctl`, полученный через `follow-branch` или указанный явно по `pinned-tested`.

Пока **не** подключены как реальные managed tools:

- `bundle`;

Для `bundle` следующий этап должен расширять общий ToolSpec/reconciler, а не добавлять отдельный install path. Выпуск готовых Windows/Linux артефактов `tunnelctl` с контрольными суммами остаётся последующим улучшением, которое позволит убрать зависимость клиента от Go.

## Безопасность

Основные инварианты:

- `unknown != ours`;
- `check` read-only;
- apply idempotent;
- никаких `git reset --hard`, `git clean`, force-update пользовательских checkout;
- source checkout отделён от installed runtime;
- installed production ref immutable; moving production branch сначала разрешается в exact SHA;
- secrets не записываются в manifest и не выводятся;
- Windows и Linux считаются first-class платформами.

Реализованный ToolSpec/manifest слой описан в [`docs/tooling_foundation_ru.md`](docs/tooling_foundation_ru.md).

Проверка core после bootstrap, поведение при повышенных правах и ограничения:
[доступность опубликованного core](docs/core_access_validation_ru.md).


## Общий проверенный каталог цен RouterAI

Контракт для внешних денежных потребителей, независимая публикация после CI и
правила последней проверенной версии: [каталог тарифов](docs/routerai_prices_contract_ru.md).
Этот канал не заменяет ручную политику моделей OpenCode и не разрешает инференс.


Исследование неоднозначных STT-метаданных #113 без обращения в поддержку:
[факты и оставшаяся локальная проверка](docs/routerai_stt_tariff_research_2026-10-29_ru.md).
Это исследовательские данные, а не разрешение новой оплаты или обновление тарифов.


Результат чтения исторических расходов и разрешённый ограниченный опыт #113:
[анализ и программа испытаний](docs/routerai_stt_agent_results_2026-10-30_ru.md).
Локальному агенту поручается только запуск с недоступным Work существующим ключом.

### Разрешения OpenCode для доверенного проекта

Из корня Git-проекта укажите существующий обычный файл, например `README.md`. Команда показывает решения работающего OpenCode до и после включения и один раз запрашивает согласие.

```console
toolchainctl project-profile enable --file README.md
toolchainctl project-profile status
toolchainctl project-profile disable
```

Отдельный просмотр доступен через `toolchainctl project-profile preview --file README.md`. Его результат можно принять параметром `--accept` с выданной контрольной суммой. Проверка запускает локальный OpenCode через настроенный SOCKS5 и удаляет свой проверочный сеанс. Для включения требуется состояние, созданное `toolchainctl apply`. Обычное обновление само профиль не включает.

В новом сеансе управляемого `opencode` или `opencode-proxied` из корня проекта агент `build` может читать, искать строку и править существующий обычный файл, а также выполнять `git status --short`. Поиск и правка проверяют разрешение читать этот файл. Для неизвестной составной команды или выхода из проекта требуется решение пользователя. Прямой запрет OpenCode сохраняет силу. Просмотр показывает решения для выбранного файла и учитывает настройки агента и сохранённые одобрения. Число окон интерфейса не измеряется.

Поддерживаются Windows и Linux x64, OpenCode 2.4.2 и 2.4.6. Пакет с правилами закреплён за [opencode_permissions@9047073](https://github.com/dilukhin/opencode_permissions/tree/904707343ef335fbe20bb16e1ebb6eb8d35f6dd9/policy). Отдельная запись в пользовательском состоянии связывает профиль с каталогом и его идентификатором. Отключение действует для новых сеансов. Глобальные правила, проектная конфигурация и текст `AGENTS.md` остаются у пользователя.
