# Известные проблемы и открытые вопросы

Найдено при сверке документации с кодом (2026-11-30). Код при этом **не менялся**: это список находок, а не сделанных исправлений.
Ссылки указывают на место в коде на момент сверки; номера строк дрейфуют, ищите по именам функций.

Связанные документы: [02](02-request-lifecycle.md), [03](03-keyword-filters.md), [04](04-llm-classification.md), [05](05-database-schema.md).

---

## 1. Возможные баги в коде

Статус у всех: **не исправлено**, не воспроизведено на живой системе (проверено чтением кода).

| # | Где | Проблема | Последствие |
|---|-----|----------|-------------|
| 1 | `_persist_crypto_cards` в [webhook.py](../webhook.py) (~1204) | В `client_ready_leads.source_lead_id` кладётся Telegram `message_id` (или `0`), а не `id` из `classified_messages_dirty`. Колонка `UNIQUE`, вставка без `ON CONFLICT` | Коллизии между чатами и сообщениями с `0`, ошибка вставки, потеря лида |
| 2 | `_persist_provider`, поиск дубля по тексту | Запрос cross-user dedup не исключает строку самого сообщения | При повторной обработке того же `message_id` сообщение может пометить само себя как дубль (`MISTAKE`). Возможность на практике не проверена |
| 3 | Dedup в traffic и crypto cards | Python считает MD5 без `strip()`, SQL сравнивает с `md5(lower(trim(text)))`. В provider и в SQL `lower` применяется в БД, в Python `text.lower()` | Пробелы по краям ломают совпадение. Для кириллицы результат `lower` в Python и в PG может расходиться (зависит от локали БД) |
| 4 | `_resolve_model` в [glossary_builder/llm.py](../glossary_builder/llm.py) | Env `GLOSSARY_MODEL`, если задан, перекрывает явно переданную модель | `PSP_PROVIDERS_MODEL` игнорируется, merchant-gate (`anthropic/claude-haiku-4.5`) уйдёт на `gpt-4.1-nano`. Если задумано иначе, это баг |
| 5 | Merchant gate при `GLOSSARY_MODEL` пустом и бэкенде `anthropic` | ID `anthropic/claude-haiku-4.5` невалиден для Anthropic API | Вызов gate падает; при ошибке gate выставляет `is_merchant=True` |
| 6 | Buyer Stage 1 (Haiku) в [single_classifier.py](../glossary_builder/single_classifier.py) (~473) | Нет try/except, в отличие от остальных стадий (fail-open) | Сбой API теряет результат buyer и каскад для сообщения |
| 7 | Скам-детектор | Строка скама пишется с `lead_type=NULL`, а `UNIQUE (group_id, message_id, lead_type)` не срабатывает на NULL | Повторный скам по тому же сообщению создаёт дубль строки |
| 8 | `tests/test_log_unknown_payment_methods*.py` | Импортируют `glossary_builder.geo_pipeline`, которого нет (есть только в `glossary_builder_crypto_buyers/`) | Тесты, судя по импортам, не запускаются |
| 9 | Docstring'и `intent_filter.py`, `intent_filter_psp_providers.py`, `intent_filter_crypto_buyers.py` и harness provider-фильтра | Написано «AND», код делает OR (у provider: `NOT anti AND (term OR signal)`) | Вводит в заблуждение, поведение корректно описано в [docs/03](03-keyword-filters.md) |
| 10 | [intent_filter_crypto_cards.py](../Crypto_cards_glossary_builder/intent_filter_crypto_cards.py) | 74 из 263 intent-сигналов записаны как regex (`\b...`), а матчинг идёт подстрокой (`s in low`) | Эти 74 сигнала никогда не срабатывают |
| 11 | Traffic intent-сигнал `крипт` | Одиночная подстрока | Любое сообщение со словом про крипту проходит фильтр traffic. Сознательно ли, неизвестно |
| 12 | Пути в `run_traffic_glossary.py:67`, `run_traffic_inference.py:49`, `run_provider_inference.py:189` | Дефолты указывают на `Traffic_classifier/...` и `PSP_provider_glossary_builder` (опечатка), runtime читает `Traffic_glossary_builder/data/...` и `PSP_providers_glossary_builder/data/...` | Скрипты без явного `--db` пишут не туда, где читает runtime |
| 13 | `run_stage1b_crypto_buyers.py` | Дефолт `data/output/glossary.db` и `--replace` по умолчанию | Запуск без `--db` стирает `intent_glossary` buyer'а |
| 14 | `crypto_buyer_classifier` | Ждёт `data/output/crypto_glossary/glossary_primary_sense_only.json`, папки `crypto_glossary` нет | Зависит от окружения, см. вопрос 5 ниже |
| 15 | Resolver расхождений traffic gate (`claude-sonnet-5-5`) через OpenRouter-fallback в [glossary_builder/llm.py](../glossary_builder/llm.py) (2026-12-01) | Отключение reasoning работает только для Haiku; у Sonnet при `max_tokens=400` JSON обрезается | `gate_api_error` → лид помечается `UNCERTAIN` вместо решения resolver'а. Найдено при eval; не исправлено, воспроизведено на локальной машине (там прямой Anthropic API отдаёт 400) |
| 16 | Buyer судья `codebook_v1` (B21 против B22), найдено 2026-12-02 | «Ищем провайдеров в каскад … свободная ликвидность 10–15кк в сутки» судья снимает по B22 (голос провайдера), хотя это дословный пример покупателя из П2 Антона (B21) | Повторяющееся объявление теряется как лид. Судья заморожен (решение 2026-12-02: не подгонять дальше), не исправлено |
| 17 | Buyer судья `codebook_v1` (B24 против B25) | «Looking for India and Africa solutions», «ищу прямые решения по DRC» снимаются по B24 (нет предмета), хотя по П7 «решение на гео» — платёжный термин (B25) | 3–4 строки на 400 в eval; прод снимал их так же. Ждёт решения Антона (вопрос 17) |
| 18 | Traffic судья `codebook_v1`, сторона | «DIRECT BUYING TEAM … live traffic, CPL/CRG» судья относит к продавцу, по П4 Антона это покупатель | Неверная сторона у части покупателей трафика |
| 19 | Webhook при `TABLE_PREFIX` | Префикс применяется к `classified_messages_dirty`, `client_ready_leads`, `dedup_log`, но geo-пайплайн пишет без префикса в `geo_normalization_map`, `geo_unknown_values`, `payment_unknown_values` | Тестовый прогон с префиксом всё равно пишет в эти общие таблицы |
| 20 | Gate buyer в кодбуке ([buyer_codebook.py](../glossary_builder/buyer_codebook.py), `GATE_RULES`) | Перенос G1–G5 ведёт себя не так, как боевой `_GATE_V5_SYSTEM` (на регрессии 14 против 11 настоящих лидов с `UNCERTAIN`); G6 добавлен, но не проверен на пользу | Gate из кодбука не подключён; боевой gate не менялся |

---

## 2. Что нужно прояснить

Ответы нельзя получить из репозитория, нужен доступ к проду или решение владельца.

| # | Вопрос | Почему важно | Связано с |
|---|--------|--------------|-----------|
| 1 | Существует ли на сервере `Crypto_cards_classifier/data/crypto_cards_glossary.db`? В репозитории такой папки нет (`*.db` в `.gitignore`) | Если файла нет, загрузчик возвращает `[]`, и `pre_filter_enabled=False`: префильтр Crypto Cards, включая stop-слова, молча выключен | [03](03-keyword-filters.md), [05](05-database-schema.md) |
| 2 | ~~Какое значение `BUYER_PROMPT_VERSION` в проде?~~ Закрыт 2026-12-02: на проде `bp-v4`, `JUDGE_MODEL=google/gemini-3.1-flash-lite`, `PROVIDER_JUDGE_PROMPT=codebook` | Определяет реальный buyer-промпт | [02](02-request-lifecycle.md), [04](04-llm-classification.md) |
| 3 | Сознательно ли provider-фильтр переведён с AND на OR? Строка с OR появилась в коммите `97811fb` | Docstring и harness говорят AND. Если OR намеренный, исправить docstring; если нет, вернуть AND | [03](03-keyword-filters.md) |
| 4 | Нужны ли триггеры `psp_lead_on_insert/update` на `client_ready_leads`? Текущий код `lead_type='psp_provider'` туда не пишет (только legacy `PSP_providers_classifier`) | Либо туда пишет внешний сервис, либо это остаток старого классификатора | [05](05-database-schema.md) |
| 5 | Откуда в проде берётся глоссарий Crypto Buyer? `data/output/crypto_glossary/glossary.sqlite` нет, фильтр падает на `data/output/glossary.db` (buyer) | Если fallback не задуман, crypto-buyer фильтруется глоссарием buyer'а | [03](03-keyword-filters.md) |
| 6 | Где в проде хранится таблица `crypto_cards_glossary_enriched` и какой скрипт её создаёт? Скрипта нет в репозитории | Воспроизводимость сборки глоссария Crypto Cards | [05](05-database-schema.md), [06](06-glossary-building.md) |
| 7 | Должен ли buyer Stage 1 (Haiku) быть fail-open, как остальные стадии? | См. баг №6 | [04](04-llm-classification.md) |
| 8 | Должен ли `GLOSSARY_MODEL` перекрывать явные модели пайплайнов? | См. баги №4 и №5 | [04](04-llm-classification.md) |
| 9 | Какая из двух функций на `banned_usernames` (`notify_banned_username_added` или `notify_banned_usernames_changed`) шлёт NOTIFY в канал `banned_usernames_changed`? Тела `notify_*` в дамп не входят | Понимание работы кеша бан-листа в реальном времени | [05](05-database-schema.md) |
| 10 | Содержит ли `OPENAI_API_KEY` в проде ключ OpenRouter? RAG-эмбеддинги (`perplexity/pplx-embed-v1-0.6b`) идут на OpenRouter с этим ключом | Иначе RAG buyer не стартует | [04](04-llm-classification.md), [05](05-database-schema.md) |
| 11 | Дата дампа `pg_schema.sql`: в заголовке файла нет даты и флага `--schema-only`; утверждение «снят 2026-11-30» по файлу не проверить | Актуальность описания схемы | [05](05-database-schema.md) |
| 12 | Traffic codebook v1: как считать «смесь трафика и платёжных услуг» (T21) — `UNCERTAIN` или лид по главной услуге? Ждём ответ Антона | От этого зависят строки вроде «Tsukio: media buying + OTC/crypto settlements» | [04](04-llm-classification.md) |
| 13 | Traffic codebook v1: агентства «high-risk media buying» без названной ниши (T3 против T1), например ANAXEO | Спорная граница фильтра вертикали | [04](04-llm-classification.md) |
| 14 | Traffic codebook v1: правила T3 и T17 помечены флагом W (Антон не подтвердил окончательно); нумерация правил не согласована с skills `tellsign-payment-leads` и `tellsign-traffic-leads` | Единые id правил в `judge_reason` | [04](04-llm-classification.md) |
| 15 | Buyer: набор платёжных трейдеров («ищем платёжных трейдеров и команды по РФ», «Looking for traders and DIRECT providers, pay-in/pay-out») — лид или нет? Антон пока не решил | Сейчас MISTAKE (B5); такие строки исключены из eval | [04](04-llm-classification.md) |
| 16 | Buyer: шаблон «We looking for payment solutions in [гео] … local accounts, high limits, T+0, C2b» — закупка платёжного решения или покупка аккаунтов (B4)? | Повторяющийся автор; исключено из eval до решения | [04](04-llm-classification.md) |
| 17 | Buyer: «solutions + гео» без других деталей — лид по П7 (B25) или «нет предмета» по П6 (B24)? | См. баг №17 | [04](04-llm-classification.md) |
| 18 | Buyer: «MB» в платёжных чатах = media buyer (решено 2026-12-02, ~90%), из-за этого снят B18 «looking for [geo] from MB». Подтверждает ли Антон? | Если MB = merchant bank, B18 надо вернуть | [04](04-llm-classification.md) |
| 19 | Provider `codebook_v4` снимает 99 из 294 прод-лидов за 23–27.11 (61 уникальный текст); Антон ожидал минус 25–35 в неделю. Из этих текстов Антон видел только часть | Проверить неразмеченные снятия перед выкатом флага (`week_data/judge_replay_W48.xlsx`, лист «Все изменения») | [04](04-llm-classification.md) |

---

## 3. Не проверялось

- Содержимое `impovements/` глубже имён папок.
- Тесты в `tests/` целиком (читались только импорты и имена).
- Поведение `OPENAI_BASE_URL`: описано как читаемое openai SDK, исходники SDK не смотрелись.
- Всё, что зависит от живой БД и прод-окружения (см. раздел 2).
