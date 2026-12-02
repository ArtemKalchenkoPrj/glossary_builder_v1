"""Buyer codebook (single source of truth for the buyer judge and the certainty gate rules).

Version 0 was a behaviour-preserving transcription of the production prompts:
  * the judge prompt `bp-v4` (glossary_builder/cli.py: _JUDGE_SYSTEM_V2 + the bp-v3 and bp-v4 additions),
  * the certainty gate v5 (glossary_builder/single_classifier.py: _GATE_V5_SYSTEM).
Version 1 adds the reviewer's week-2026-W48 decisions (P2, P5, P6, P7, P8, UNCERTAIN; see CODEBOOK_CHANGELOG). P1/P3/P4 of that document are
provider / traffic rules and are not part of the buyer judge (P1 is the same idea as B4/B26 here).

Rules for editing (same as provider_codebook.py / traffic_codebook.py):
  * rule ids are stable: never renumber or reuse an id; a retired rule gets status="retired";
  * ids carry the prefix "B" (buyer) so they never collide with the provider ("P") and traffic ("T") codebooks;
  * any change to the meaning of a rule bumps CODEBOOK_VERSION and is logged in CODEBOOK_CHANGELOG.

Judge output (step 0 keeps the production fields and only adds the ids of the rules that decided):
  {"verdict": "REAL_LEAD|MISTAKE", "reason": "...", "uncertainty_reason": null|"<id>", "rules": ["B14", "B1"]}
stored in judge_reason as "[bb0] B14, B1: reason" (the first id is the decisive one).

The extractor (RAG few-shot, lead_prompt_versions.py), Stage1, anti-filter and the cascade are NOT part of this codebook.
"""
from __future__ import annotations

import csv
import io

CODEBOOK_VERSION = "1"

CODEBOOK_CHANGELOG = [
    ("1", "2026-12-01", "Reviewer's W48 decisions (P2, P5, P6, P7, P8, UNCERTAIN) added as B21-B26 + G6; B20 retired (never applicable, replaced by B23/B24); "
                        "conflicts B2/B16/B12, B2/B18, B9/B19, B13 resolved by editing B1, B2, B6, B12, B13, B16, B19 and retiring B18 (MB = media buyer)."),
    ("0", "2026-12-01", "Step 0: transcription of the production judge bp-v4 and gate v5, no new rules. Known conflicts are listed in KNOWN_CONFLICTS."),
]

REAL, MISTAKE, SEE = "REAL_LEAD", "MISTAKE", "SEE"

# id, group, verdict, ru, en, example, stages ("J" judge), status
_R = [
    # ---- A. what a lead is -------------------------------------------------------------------------------------
    ("B1", "A", REAL,
     "Лид это сообщение ПОКУПАТЕЛЯ (оператор iGaming, аффилиат, мерчант, платформа), который АКТИВНО ищет платёжный СЕРВИС (PSP, эквайер, шлюз, "
     "оркестратор, интеграцию платёжного метода) И называет конкретную потребность: вертикаль, гео, платёжный метод, объём или оцениваемого провайдера. "
     "Исключение (B23): прямой запрос PSP / платёжного шлюза / процессинга не требует дополнительных деталей.",
     "LEAD = a message from a BUYER (iGaming operator, affiliate, merchant, platform) ACTIVELY SHOPPING for a payment SERVICE (PSP, acquirer, "
     "gateway, orchestrator, payment method integration) AND signals a concrete need: specific vertical, geo, payment method, volume, "
     "or provider being evaluated. Exception (B23): a direct ask for a PSP / payment gateway / processing platform needs no further detail.",
     "", "J", "active"),

    # ---- B. ALWAYS MISTAKE ---------------------------------------------------------------------------------------
    ("B2", "B", MISTAKE,
     "Инфраструктура аффилиатов / медиабаинга: '#buying' / '#WTB' + список гео + 'MB only' / 'direct MB' БЕЗ платёжного метода или термина (с ними: B16); 'лейка' / 'приемка' + гео БЕЗ явного "
     "контекста казино/платформы; 'фанел' / 'funnel' + MB; 'филлер'; 'CPA test' / 'CRG' / 'cap for testing' / 'refs'; 'looking for MB' / 'only MB' / "
     "'direct MB' БЕЗ явной вертикали (casino/igaming/sportsbook).",
     "AFFILIATE / MEDIA BUYING INFRASTRUCTURE (never REAL_LEAD): "
     "'#buying' / '#WTB' + geo list + 'MB only' / 'direct MB' / 'only MB' WITHOUT a payment method or payment term (with one: see B16) = media buyers sourcing merchant banks for traffic funnels, NOT casino operators "
     "seeking PSP. 'лейка' / 'приемка' + geo WITHOUT explicit casino/platform context = traffic infrastructure for media buying, NOT payment-service "
     "procurement. 'фанел' / 'funnel' + MB = media buying funnel infrastructure. 'филлер' = payment fill partner for media buying, NOT PSP procurement. "
     "'CPA test' / 'CRG' / 'cap for testing' / 'refs' = affiliate marketing terms indicating traffic sourcing, NOT payment procurement. "
     "'looking for MB' / 'only MB' / 'direct MB' WITHOUT explicit vertical (casino/igaming/sportsbook) = merchant bank sourcing for affiliates, NOT a PSP lead.",
     "", "J", "active"),
    ("B3", "B", MISTAKE,
     "P2P-обмен криптовалюты (самый частый ложный лид): 'нужен USDT TRC20', 'need USDT exchanger', 'INR to USDT', 'need bulk USDT', 'интересует тезер TRC20'. "
     "Это обмен валюты, а не закупка платёжного сервиса; большой объём сам по себе лидом не делает. Исключение: 'нужен USDT settlement для казино' "
     "с явной бизнес-вертикалью это лид.",
     "P2P CRYPTO EXCHANGE (most common false positive): 'нужен USDT TRC20', 'need USDT exchanger', 'INR to USDT', 'need bulk USDT', "
     "'интересует тезер TRC20' = buying/selling cryptocurrency is currency exchange, NOT payment-service procurement. Large volume alone does NOT make it "
     "a lead. Exception: 'нужен USDT settlement для казино' WITH explicit business vertical IS a lead.",
     "", "J", "active"),
    ("B4", "B", MISTAKE,
     "Покупка банковских счетов / дропов: 'need indian bank accounts', 'need JK IDBI BOI accounts', 'нужна приемка по КЗ физ счета', "
     "'need saving/corporate accounts', 'нужен абанк', 'нужны [гео] в Ибан' (IBAN-счета), 'UPI account' / 'API redirection channel that generates a UPI account', "
     "'account options'. Покупка счетов или финансовой инфраструктуры это не закупка платёжного сервиса.",
     "BANK ACCOUNT / DROP PURCHASES: 'need indian bank accounts', 'need JK IDBI BOI accounts', 'нужна приемка по КЗ физ счета', "
     "'need saving/corporate accounts', 'нужен абанк', 'нужны [гео] в Ибан' (IBAN accounts), 'UPI account' / 'API redirection channel that generates a UPI account', "
     "'account options' = buying bank accounts or acquiring financial infrastructure is NOT payment-service procurement.",
     "", "J", "active"),
    ("B5", "B", MISTAKE,
     "Найм агентов / держателей карт: 'looking for Indian P2P agents/traders', 'need powerful Indian agent to provide accounts', "
     "'searching for cardholders', 'looking for Four Parties agents'. Поиск партнёров денежной инфраструктуры это не покупатель PSP.",
     "AGENT / CARDHOLDER RECRUITMENT: 'looking for Indian P2P agents/traders', 'need powerful Indian agent to provide accounts', "
     "'searching for cardholders', 'looking for Four Parties agents' = recruiting money infrastructure partners is NOT a buyer looking for PSP.",
     "", "J", "active"),
    ("B6", "B", MISTAKE,
     "Проверка репутации / нетворкинг: 'Кто работал с X?', 'отзывы о X', 'кто использует X' без собственной потребности в закупке.",
     "DUE-DILIGENCE / NETWORKING: 'Кто работал с X?' / 'отзывы о X' / 'кто использует X' = reputation check without stating own procurement need. "
     "'Посоветуйте / кто знает' + a PSP / payment platform request is NOT due diligence: see B23.",
     "", "J", "active"),
    ("B7", "B", MISTAKE,
     "Пульс рынка: 'ситуация с X', 'у всех отлетела SEPA?' это исследование, а не закупка.",
     "MARKET-PULSE: 'ситуация с X', 'у всех отлетела SEPA?' = research, not procurement.",
     "", "J", "active"),
    ("B8", "B", MISTAKE,
     "Голос продавца: 'у нас есть X', 'мы предлагаем', списки возможностей с Telegram CTA, питчи агрегаторов.",
     "SELLER VOICE: 'у нас есть X', 'мы предлагаем', capability lists with Telegram CTA, sell-side aggregator pitches.",
     "", "J", "active"),
    ("B9", "B", MISTAKE,
     "Чужая вертикаль: аффилиат/трафик ('ищу трафик', 'ищу реклов', 'объёмы гембл'); поиск бренда/оператора ('контакты казино X', 'MGA licensed brands'); "
     "корпоративное/юридическое ('регистрация юрлица', 'готовая компания'); личный крипто-кошелёк, найм, консалтинг, M&A, жалобы, сводки ботов, "
     "личные транзакции (отели, визы).",
     "WRONG VERTICAL: Affiliate/traffic: 'ищу трафик', 'ищу реклов', 'объёмы гембл'. Brand/operator search: 'контакты казино X', 'MGA licensed brands'. "
     "Corporate/legal: 'регистрация юрлица', 'готовая компания'. Personal crypto wallet, hiring, consulting, M&A, complaints, bot summaries, "
     "personal transactions (hotels, visas).",
     "", "J", "active"),
    ("B10", "B", SEE,
     "'приемка' + ('трафик' / 'игроки' / 'верифицированные игроки' / 'гембет трафик') БЕЗ платёжных терминов: MISTAKE. "
     "Но 'приемка' + гео БЕЗ слов про трафик: REAL_LEAD.",
     "'ПРИЕМКА' WITH TRAFFIC CONTEXT: 'приемка' + ('трафик'/'игроки'/'верифицированные игроки'/'гембет трафик') WITHOUT payment infra terms -> MISTAKE. "
     "BUT: 'приемка' + geo WITHOUT traffic terms -> REAL_LEAD.",
     "", "J", "active"),
    ("B11", "B", MISTAKE,
     "Повторяющийся спам: одинаковые сообщения одного пользователя с брендом и фиксированными ставками. Исключение: 'Курс: Рапира' в настоящей закупке: REAL_LEAD.",
     "REPETITIVE SPAM: same messages by same user with brand + fixed rates -> MISTAKE. Exception: 'Курс: Рапира' in genuine procurement -> REAL_LEAD.",
     "", "J", "active"),
    ("B12", "B", MISTAKE,
     "Запросы трафика / медиабаинга: хэштеги '#buying' / '#traffic' / '#media' без платёжного метода или термина (с ними: B16); 'direct brand looking for [geo]' "
     "БЕЗ платёжных терминов; 'looking for MB' / 'looking for [geo] from MB' (MB = media buyer); "
     "'реклы' / 'рекламодателей' / 'прямой рекл' (ищут рекламодателей); 'офшорный продукт' БЕЗ платёжных терминов.",
     "MISTAKE - TRAFFIC/MEDIA BUYING REQUESTS: '#buying' / '#traffic' / '#media' hashtags WITHOUT a payment method or payment term (with one: see B16) -> MISTAKE. "
     "'direct brand looking for [geo]' WITHOUT payment terms -> "
     "MISTAKE. 'looking for MB' / 'looking for [geo] from MB' (MB = media buyer) -> MISTAKE. 'реклы' / 'рекламодателей' / 'прямой рекл' -> MISTAKE (seeking advertisers). "
     "'офшорный продукт' WITHOUT payment terms -> MISTAKE.",
     "", "J", "active"),
    ("B13", "B", MISTAKE,
     "Обнал / мошенничество: 'VCC-букинг' (схема мошенничества); 'залью' / 'залить' + объём (жаргон обнала); 'обнал' в нике или тексте; "
     "'терминал' + MCC-код без платёжного контекста; 'мат' (данные карт для кардинга) + '3д мерчант' + процент автору ('мой процент', '60/40 в мою'). "
     "'залью трафик' это не обнал, а предложение трафика (B9).",
     "MISTAKE - OBNAL / FRAUD PATTERNS: 'VCC-букинг' / 'vcc букинг' -> MISTAKE (fraud scheme). 'залью' / 'залить' + volume -> MISTAKE (cash-out jargon; "
     "'залью трафик' is an offer of ad traffic, see B9). "
     "'обнал' in username or text -> MISTAKE. 'терминал' + MCC code without payment context -> MISTAKE. 'мат' (card data for carding) + '3д мерчант' + a profit "
     "share to the author ('мой процент', '60/40 в мою') -> MISTAKE (carding).",
     "", "J", "active"),

    # ---- C. ALWAYS REAL_LEAD -------------------------------------------------------------------------------------
    ("B14", "C", REAL,
     "Явное 'ищу PSP / платежку / процессинг' + вертикаль / гео / объём.",
     "Explicit 'ищу PSP/платежку/процессинг' + vertical/geo/volume.", "", "J", "active"),
    ("B15", "C", REAL,
     "'у кого есть [платёжное решение]': вопросы о наличии.",
     "'у кого есть [payment solution]' possession questions.", "", "J", "active"),
    ("B16", "C", REAL,
     "'#buying' + конкретное гео / метод И платёжный метод или платёжный термин (PSP, acquiring, processing, названный метод). "
     "'#buying' + гео + 'MB only' без платёжного метода или термина это B2.",
     "'#buying' + specific geo/method AND a payment method or payment term (PSP, acquiring, processing, a named method). "
     "'#buying' + geo + 'MB only' with no payment method or term is B2 (MISTAKE).", "", "J", "active"),
    ("B17", "C", REAL,
     "'+1' / 'присоединюсь к запросу' в платёжном контексте.",
     "'+1' / 'присоединюсь к запросу' in payment context.", "", "J", "active"),
    ("B18", "C", REAL,
     "RETIRED v1: 'looking for [geo] from MB' считалось закупкой мерчант-банков. По решению автора кодбука 'MB' в платёжных чатах это media buyer (~90%), "
     "поэтому такие сообщения теперь B2 / B12 (MISTAKE).",
     "RETIRED v1: 'looking for [geo] from MB' used to be merchant bank sourcing. 'MB' in payment chats is a media buyer (~90%), so these are now B2 / B12 (MISTAKE).",
     "", "J", "retired"),
    ("B19", "C", REAL,
     "OVERRIDE, платёжный трафик (перекрывает B9 'чужая вертикаль: трафик' и B12): 'traffic' / 'трафик' + КОНКРЕТНЫЕ НАЗВАНИЯ ПЛАТЁЖНЫХ МЕТОДОВ это платёжный объём, "
     "а не рекламный трафик. Методы: Bkash, Nagad, Mpesa, UPI, PhonePe, Google Pay, PIX, Boleto, Gcash, GrabPay, P2P, СБП, C2C, QRIS, PromptPay, bank transfer, "
     "cards, e-wallet, любой названный платёжный сервис. Тест: настоящий медиабаер перечисляет ВЕРТИКАЛИ (gambling, dating, nutra); если после 'трафик' "
     "перечислены ПЛАТЁЖНЫЕ МЕТОДЫ: REAL_LEAD. Примеры: 'looking for traffic for Bkash, Nagad, Mpesa'; 'need traffic for PIX, Boleto'; 'нужен трафик P2P, СБП, C2C'; "
     "'ищем трафик на UPI, PhonePe'.",
     "OVERRIDE - PAYMENT TRAFFIC (overrides B9 'WRONG VERTICAL: traffic' and B12): 'traffic'/'трафик' + SPECIFIC PAYMENT METHOD NAMES = payment volume. This is NOT "
     "advertising/media traffic. This IS a payment processing need. Payment methods: Bkash, Nagad, Mpesa, UPI, PhonePe, Google Pay, PIX, Boleto, Gcash, "
     "GrabPay, P2P, СБП, C2C, QRIS, PromptPay, bank transfer, cards, e-wallet, any named payment service. KEY TEST: a real media buyer lists VERTICALS "
     "(gambling, dating, nutra). If the message lists PAYMENT METHODS after 'traffic' -> REAL_LEAD. Examples that are REAL_LEAD: "
     "'looking for traffic for Bkash, Nagad, Mpesa'; 'need traffic for PIX, Boleto'; 'нужен трафик P2P, СБП, C2C'; 'ищем трафик на UPI, PhonePe'. "
     "-> ALWAYS REAL_LEAD. Do NOT apply the 'WRONG VERTICAL: traffic' rule here.",
     "", "J", "active"),

    # ---- D. group context ------------------------------------------------------------------------------------------
    ("B20", "D", SEE,
     "Правила контекста группы для судьи: если группа 'traffic-heavy', для REAL_LEAD требуются ЯВНЫЕ платёжные термины (расплывчатый интерес покупателя + гео "
     "сами по себе: MISTAKE). Если контекста группы нет, короткие расплывчатые сообщения без платёжных терминов: MISTAKE.",
     "GROUP CONTEXT RULES FOR JUDGE: If group context says traffic-heavy: require EXPLICIT payment terms for REAL_LEAD; vague buyer-intent + geo alone -> MISTAKE. "
     "If no group context: short vague messages without payment terms -> MISTAKE.",
     "", "J", "retired"),   # v1: the judge never receives the group context, so this rule could not apply; replaced by B23 / B24

    # ---- v1 additions: reviewer's W48 decisions ---------------------------------------------------------------------
    ("B21", "C", REAL,
     "Платёжный жаргон (П2): 'трафик' в платёжных чатах это объём платежей. Мерчант / оператор с СОБСТВЕННЫМ объёмом, который ищет провайдеров или обработку, "
     "это покупатель: 'есть (много) трафика на ваши карты / за транзу', 'мерчант с собственным трафиком ищет трейдеров / обработку', "
     "'ищем провайдеров в каскад, свободная ликвидность 10-15кк в сутки'. Не отбрасывать как медиабаинг.",
     "RU PAYMENT JARGON (side = who brings the money flow): 'трафик' in payment chats means payment volume, not ad traffic. A merchant / operator with ITS OWN "
     "volume looking for providers or processing is the buyer: 'есть (много) трафика на ваши карты/за транзу', 'мерчант с собственным трафиком ищет "
     "трейдеров/обработку', 'ищем провайдеров в каскад, свободная ликвидность 10-15кк в сутки' -> REAL_LEAD. Do not reject these as media buying.",
     "", "J", "active"),
    ("B22", "B", MISTAKE,
     "Платёжный жаргон, голос провайдера (П2): 'ищем мерчей (мерчантов)', 'ищем объёмы по методу ...', 'заберу ... любой объём', агент-посредник "
     "'набираем PSP в каскад', ставки по методам (НСПК 20%, БТ ПДФ 12,5%): у автора есть мощности обработки и он ищет объём. Это продавец, не покупатель PSP. "
     "Вопрос 'у кого есть свободный объём / поток по методу' (автор ищет, кто даст объём) тоже голос провайдера. "
     "Найм трейдеров с реквизитами карт и номеров это схема дропов (B5).",
     "RU PAYMENT JARGON, PROVIDER VOICE: 'ищем мерчей (мерчантов)', 'ищем объёмы по методу ...', 'заберу ... любой объём', intermediary/aggregator agent "
     "'набираем PSP в каскад', rates per method (НСПК 20%, БТ ПДФ 12,5%) = the author HAS processing capacity and wants volume = a seller, NOT a buyer of PSP "
     "-> MISTAKE. A question 'у кого есть свободный объём / поток по методу' (the author looks for someone who can give volume) is provider voice too. "
     "Recruiting traders WITH requisites ('трейдеры с реквизитами карт и номеров') is a drop scheme (B5).",
     "", "J", "active"),
    ("B23", "C", REAL,
     "Короткий прямой запрос PSP (П5): 'I need a payment gateway', 'посоветуйте PSP', 'какая процессинг площадка надёжная' это REAL_LEAD даже без гео, вертикали и метода. "
     "'Посоветуйте / кто знает' здесь сигнал закупки, а не due diligence. Просьба о контактах конкретных PSP ('поделитесь контактами Astropay / Nuvei'): REAL_LEAD. "
     "Запрос возможности приёма платежей мерчантом (SEPA Direct Debit, creditor ID, эквайринг) не относится к B4: B4 это покупка или аренда чужих счетов. "
     "Нужен именно платёжный термин (PSP, шлюз, процессинг, платёжка, пп, приём платежей): 'провайдеры' игр / спортбука ('sportsbook providers') это не PSP. "
     "Мерчант может описывать СВОЙ бизнес любой вертикали (IT, курсы, telehealth), это не B9: B9 про запросы консалтинга / найма как таковые.",
     "DIRECT PSP ASK: a direct ask for a payment gateway / PSP / processing platform ('I need a payment gateway', 'посоветуйте PSP', 'какая процессинг площадка "
     "надёжная') is REAL_LEAD even without geo, vertical or method. 'Посоветуйте / кто знает' is a buying signal here, not due diligence. Asking for contacts of "
     "specific PSPs ('поделитесь контактами Astropay/Nuvei') is REAL_LEAD. A request for a merchant-collection capability (SEPA Direct Debit, creditor ID, "
     "acquiring) is not the BANK ACCOUNT / DROP exclusion (B4): that exclusion is for buying or renting someone else's accounts. "
     "A payment term is required (PSP, gateway, processing, платёжка, пп, payment acceptance): 'providers' of games / sportsbook content ('sportsbook providers') are not PSPs. "
     "A merchant may describe ITS OWN business of any vertical (IT, courses, telehealth): that is not B9, which is about consulting / hiring requests as such.",
     "", "J", "active"),
    ("B24", "B", MISTAKE,
     "Нет предмета и нет стороны (П6): если сообщение не называет ни предмет (платёжный метод, PSP, гео и модель), ни сторону, это MISTAKE. Сторону не выводить из ника "
     "автора и названия чата. 'Ищем партнёров, гемблинг', 'открыты к партнёрствам', 'ищу контакты аффменеджеров' это MISTAKE. Голый бренд без указания, что нужно "
     "('Ищу прямого рекла 1xbet. Гео тир 2-3'), это MISTAKE. 'Площадка с трафиком + откупы / страховой' в платёжных чатах это P2P-площадка: MISTAKE. "
     "Не применять, если есть прямой запрос PSP (B23) или названный платёжный метод.",
     "NO OBJECT, NO SIDE: if the message names neither the object (a payment method, a PSP, geo + model) nor the side, it is MISTAKE. Do not infer the side from "
     "the author's username or the chat name. 'Ищем партнёров, гемблинг', 'открыты к партнёрствам', 'ищу контакты аффменеджеров' are MISTAKE. A bare brand "
     "without saying what is wanted ('Ищу прямого рекла 1xbet. Гео тир 2-3') is MISTAKE. 'Площадка с трафиком + откупы/страховой' in payment chats is a P2P "
     "trading platform -> MISTAKE. Does not apply when a direct PSP ask (B23) or a named payment method is present.",
     "", "J", "active"),
    ("B25", "D", SEE,
     "Граница доменов (П7): платёжные термины, а не трафик: 'Решение на <geo>', 'Intent', 'UPI', 'квази'. '#selling + список гео' без платёжных слов это трафик (B9, MISTAKE). "
     "Если сообщение не платёжный лид, но может быть лидом на трафик, судья всё равно возвращает MISTAKE: другие пайплайны работают параллельно, "
     "в причине не писать 'это медиабаинг, а не платежи' как единственное основание, если платёжный термин в тексте есть.",
     "DOMAIN BOUNDARY: 'Решение на <geo>', 'Intent', 'UPI', 'квази' are PAYMENT terms, not traffic terms. '#selling + geo list' with no payment words is traffic "
     "(B9, MISTAKE). Before rejecting a message as 'media buying, not payments', check that it contains no payment term; if it does, judge it as a payment message.",
     "", "J", "active"),
    ("B26", "B", MISTAKE,
     "Скам-схемы (П8): покупка готовых бизнес-кошельков / аккаунтов (Paytm Biz, GPay Biz, PhonePe Biz) это покупка аккаунтов, не запрос PSP. "
     "'Депозит+' / 'залив с гарантом' / 'адекватный %' за приём денег на чужие реквизиты это схема дропов. Бюджеты на кардинг ('рекламный бюджет карж', "
     "'льём на карже') это MISTAKE даже у продавца трафика.",
     "SCAM SCHEMES: buying ready-made merchant/business wallet accounts (Paytm Biz, GPay Biz, PhonePe Biz) is account purchase -> MISTAKE, not a PSP request. "
     "'Депозит+' / 'залив с гарантом' / 'адекватный %' for accepting money on someone's requisites marks a drop scheme -> MISTAKE. Carding budgets "
     "('рекламный бюджет карж', 'льём на карже') -> MISTAKE even for a traffic seller.",
     "", "J", "active"),
]

RULES = [dict(zip(("id", "group", "verdict", "ru", "en", "example", "stages", "status"), r)) for r in _R]
RULE_IDS = [r["id"] for r in RULES]

GROUP_TITLES = {
    "A": "WHAT A LEAD IS",
    "B": "ALWAYS MISTAKE - these patterns are NEVER leads (unless the rule states an exception)",
    "C": "ALWAYS REAL_LEAD - never return MISTAKE for these",
    "D": "CONTEXT RULES",
}
GROUP_TITLES_RU = {"A": "Что такое лид", "B": "Всегда MISTAKE", "C": "Всегда REAL_LEAD", "D": "Контекст"}

# uncertainty_reason categories of the judge (stored in classified_messages_dirty.uncertainty_reason; names must not change)
# name -> (verdict it applies to, ru, en)
UNCERTAINTY_REASONS = {
    "ambiguous_role": (
        REAL,
        "Есть платёжные термины и правдоподобная потребность, но роль автора неясна: покупатель, продавец, проверяющий рынок или посредник. "
        "Нет явной самоидентификации ('мы казино', 'we are platform'). Примеры: 'У кого есть хорошие условия по IN классике?'; 'Кто работает по KZ, СБП, хай-чек?'.",
        "The message contains PSP/payment terms and a plausible need, but the author's role is unclear - could be buyer, seller probing the market, or "
        "intermediary. No explicit self-ID ('мы казино', 'we are platform') and the phrasing could equally be a seller benchmarking competitors. "
        "Examples: 'У кого есть хорошие условия по IN классике?' 'Кто работает по KZ, СБП, хай-чек?'"),
    "mixed_psp_and_traffic": (
        REAL,
        "Смесь платёжной лексики с терминами трафика / аффилиатов / медиабаинга, и неясно, что главное. Примеры: 'Ищем агрегаторов/мерчей / Классика выдача от 1000₽'; "
        "'Нужен МБ + платежка под IN, высокий чек'.",
        "The message mixes PSP procurement vocabulary with traffic/affiliate/media-buying terms, and it is not fully clear which is the primary intent. "
        "The PSP signal is present but may be secondary to a traffic or media-buying request. "
        "Examples: 'Ищем агрегаторов/мерчей / Классика выдача от 1000₽' 'Нужен МБ + платежка под IN, высокий чек'"),
    "proxy_or_forwarded": (
        REAL,
        "Пересказ чужой потребности: 'у клиента', 'для друга', 'знакомый ищет', пересланное сообщение, цитата чужого запроса. "
        "Примеры: 'Знакомый ищет процессинг под гембу, KZ'; 'Переслано: ищем платежку IN/BR, деп+выплата'.",
        "The message relays someone else's need rather than the author's own: 'у клиента', 'для друга', 'знакомый ищет', forwarded-message markers, or "
        "quoting another user's request. Examples: 'Знакомый ищет процессинг под гембу, KZ' 'Переслано: ищем платежку IN/BR, деп+выплата'"),
    "crypto_psp_boundary": (
        REAL,
        "Крипто-термины (USDT, BTC, crypto settlement, crypto payouts) рядом с платёжным процессингом, и неясно: PSP с крипто-рельсами или чистый P2P-обмен / OTC. "
        "Только когда B3 и его исключение не срабатывают чисто. Примеры: 'Нужен крипто процессинг, USDT выплаты на КЗ'; 'Ищу по крипте settlement для мерчантов'.",
        "The message mentions crypto terms (USDT, BTC, crypto settlement, crypto payouts) alongside payment processing terms, and it is not clear whether the "
        "person needs a PSP with crypto rails or a pure P2P crypto exchange / OTC desk. Only set when neither the P2P-exchange ALWAYS-MISTAKE rule nor the "
        "explicit-vertical exception fires cleanly. Examples: 'Нужен крипто процессинг, USDT выплаты на КЗ' 'Ищу по крипте settlement для мерчантов'"),
    "advice_form_real_need": (
        MISTAKE,
        "Формулировка совета / due-diligence ('посоветуйте', 'кто работал с', 'подскажите', 'отзывы о'), обычно подпадающая под B6, но с конкретным гео, "
        "методом или вертикалью, за которыми похоже настоящая закупка. Примеры: 'Посоветуйте, пожалуйста, платежки с TR BIN в лс'; 'Подскажите, кто работает по Европе, классика?'.",
        "The message uses due-diligence / advice-seeking phrasing ('посоветуйте', 'кто работал с', 'подскажите', 'отзывы о') which normally matches the "
        "ALWAYS-MISTAKE due-diligence pattern, BUT also contains a specific geo, payment method, or vertical that suggests genuine procurement behind the "
        "question form. Examples: 'Посоветуйте, пожалуйста, платежки с TR BIN в лс' 'Подскажите, кто работает по Европе, классика?'"),
    "jargon_reinterpretation": (
        MISTAKE,
        "Термин со стандартным неплатёжным значением ('лейки' = воронки трафика, 'траф' = веб-трафик, 'приемка' = приём трафика), но контекст (коды гео, конверсия, "
        "финтех, названия платёжных методов) указывает на платёжное значение. Примеры: 'Ищу лейки / Словакия от 36% физ/юр (финтех/ввх)'; 'Ищу траф на Кению Mpesa, Свифт индонезия'.",
        "The message uses a term that has a standard non-PSP meaning ('лейки' = traffic funnels, 'траф' = web traffic, 'приемка' = traffic intake) BUT "
        "surrounding context (geo codes, conversion rates, fintech/payment verticals, specific payment method names) suggests the term is used in its payment "
        "infrastructure meaning. Examples: 'Ищу лейки / Словакия от 36% физ/юр (финтех/ввх)' 'Ищу траф на Кению Mpesa, Свифт индонезия'"),
    "implicit_vertical": (
        MISTAKE,
        "Запрос платёжных решений без явной рискованной вертикали, но гео, метод, уровень риска или канал её подразумевают. Отказ мог быть вызван отсутствием слова-вертикали. "
        "Примеры: 'Нужен прием по RU, классика + СБП, хай-риск'; 'Ищу выплаты IN/BR, деп+вывод, мобком'.",
        "The message asks for payment solutions without explicitly naming a high-risk vertical (iGaming, casino, forex, adult, crypto), but the combination of "
        "geo, payment method, risk level, or channel context strongly implies one. Rejection may be triggered by the literal absence of a vertical keyword. "
        "Examples: 'Нужен прием по RU, классика + СБП, хай-риск' 'Ищу выплаты IN/BR, деп+вывод, мобком'"),
    "multi_intent_contains_psp": (
        MISTAKE,
        "Несколько запросов, и хотя бы один настоящая закупка PSP, но есть и неплатёжные (трафик, найм, поиск бренда), которые могли перевесить. "
        "Примеры: 'Ищу партнёров на трафик + нужна платежка под IN'; 'Нужен МБ Tier1, + ищем процессинг CIS'.",
        "The message contains multiple distinct requests, and at least one is a genuine PSP procurement need, but the message also includes non-PSP asks "
        "(traffic, hiring, brand search, etc.) that may dominate the classification. "
        "Examples: 'Ищу партнёров на трафик + нужна платежка под IN' 'Нужен МБ Tier1, + ищем процессинг CIS'"),
    "partial_override_context": (
        MISTAKE,
        "Термин из списков ALWAYS REAL_LEAD / OVERRIDE в неоднозначном контексте: прошедшее время, отрицание, сравнение, условие, цитата. "
        "Примеры: 'Раньше работали через эквайринг X, думаем менять'; 'Если кто-то найдёт нормальный процессинг по IN, скиньте'.",
        "The message contains a term from the UNCONDITIONAL LEAD or OVERRIDE list, but the term appears in an ambiguous context: past tense, negation, "
        "comparison, conditional, or embedded in a quote/discussion. The override rule should fire, but the context weakens confidence in active buying intent. "
        "Examples: 'Раньше работали через эквайринг X, думаем менять' 'Если кто-то найдёт нормальный процессинг по IN, скиньте'"),
}
UNCERTAINTY_IDS = tuple(UNCERTAINTY_REASONS)

# Contradictions found while transcribing the production prompt (v0) and how v1 resolves them.
# (conflict, resolution, status)  status: "resolved" | "open" (needs the reviewer's decision)
KNOWN_CONFLICTS = [
    ("B2 vs B16 vs B12", "'#buying' + geo + 'MB only' was MISTAKE, REAL_LEAD and MISTAKE again. v1: with a payment method or payment term it is B16 (REAL_LEAD); "
                         "without one it is B2 / B12 (MISTAKE).", "resolved (MB = media buyer, decision of 2026-12-02)"),
    ("B2 vs B18", "'looking for MB' was MISTAKE, 'looking for [geo] from MB' REAL_LEAD. v1: MB = media buyer (decision of 2026-12-02, ~90% of cases), "
                  "B18 retired, both are MISTAKE (B2 / B12).", "resolved"),
    ("B9 vs B19", "'ищу трафик' wrong vertical vs payment traffic. v1: B19 overrides B9 and B12; B21 adds the merchant-with-own-volume case.", "resolved"),
    ("B13 vs traffic codebook", "'залью' + volume is cash-out jargon here, but 'залью трафик' is a traffic seller. v1: 'залью трафик' is B9; either way MISTAKE for the buyer judge.",
     "resolved"),
    ("B20", "Group-context rules could not apply (the judge does not receive the group context). v1: B20 retired; its 'short vague message' half is B24, "
            "and B23 now makes a direct PSP ask a lead even when short.", "resolved"),
    ("B5 vs payment-trader recruitment", "'ищем платёжных трейдеров и команды по РФ', 'Looking for traders ... IBAN ... trader share 40%': the reviewer has not decided. "
                                         "Stays MISTAKE (B5) in the buyer judge.", "open"),
]

# ---------------------------------------------------------------------------------------------------------------------
# Certainty gate v5 (runs after the judge, only for REAL_LEAD). Separate small prompt; its rules get their own ids.
# ---------------------------------------------------------------------------------------------------------------------
GATE_RULES = [
    ("G1", "CERTAIN",
     "Сообщение содержит хотя бы один ЯВНЫЙ платёжный термин: 'платёжное решение', 'платёжная система', 'платежка', 'платёжку', 'платега'; "
     "'PSP', 'payment solution/provider/gateway/processing'; 'процессинг', 'эквайринг', 'acquiring', 'gateway'; 'приём платежей', 'приём карт', 'card processing'; "
     "конкретные методы как объект поиска ('ищу/нужен/в поиске' + SBP/СБП, C2C, P2P, NSPK/НСПК, QR, Visa, Mastercard, e-wallet, JazzCash, EasyPaisa, MoMo, Boleto, "
     "QRIS, UPI, bank transfer, 'выплаты по [method]', 'прием по [method]'); 'мерчант ищет', 'мы мерчант, ищем'.",
     "CERTAIN: the message contains at least one EXPLICIT payment term: 'платёжное решение', 'платёжная система', 'платежка', 'платёжку', 'платега'; "
     "'PSP', 'payment solution', 'payment provider', 'payment gateway', 'payment processing'; 'процессинг', 'эквайринг', 'acquiring', 'gateway'; "
     "'приём платежей', 'приём карт', 'card processing'; specific payment methods as the object of search: 'ищу/нужен/в поиске' + SBP/СБП, C2C/С2С, P2P/П2П, "
     "NSPK/НСПК, QR, Visa, Mastercard, e-wallet, JazzCash, EasyPaisa, MoMo, Boleto, QRIS, UPI, bank transfer, 'выплаты по [method]', 'прием по [method]'; "
     "'мерчант ищет', 'мы мерчант, ищем' (merchant self-ID + search)."),
    ("G2", "UNCERTAIN",
     "Нет явного платёжного термина, только расплывчатые слова: 'провайдер(ы)' отдельно, 'решение(я)' отдельно, 'приёмка' / 'прием' без 'платежей' / 'карт', "
     "'обработка' отдельно, только термины трафика / объёма ('трафик', 'объем', 'дадим объем'), только гео без платёжного контекста. "
     "uncertainty_reason: no_explicit_payment_term.",
     "UNCERTAIN: the message does NOT contain any explicit payment term from G1; only vague words: 'провайдер' / 'провайдеры' alone, 'решение' / 'решения' alone, "
     "'приёмка' / 'прием' alone without 'платежей' / 'карт', 'обработка' alone, only traffic/volume terms ('трафик', 'объем', 'дадим объем'), only geo without "
     "payment context ('Узбекистан живой', 'у кого есть [country]'). uncertainty_reason: no_explicit_payment_term."),
    ("G3", "UNCERTAIN",
     "Сообщение про трафик / аффилиатов, а не платежи. uncertainty_reason: traffic_not_payments.",
     "UNCERTAIN: message is about traffic/affiliates, not payments. uncertainty_reason: traffic_not_payments."),
    ("G4", "UNCERTAIN",
     "Сообщение пересылает чужую потребность. uncertainty_reason: proxy_request.",
     "UNCERTAIN: message forwards someone else's need (proxy request). uncertainty_reason: proxy_request."),
    ("G5", "UNCERTAIN",
     "Только вопрос-опрос без собственной платёжной потребности. uncertainty_reason: survey_question.",
     "UNCERTAIN: message only asks a survey question without stating own payment need. uncertainty_reason: survey_question."),
    ("G6", "UNCERTAIN",
     "Только сторона без объёмов и условий; платёжное предложение держится на ссылках / аккаунтах, а не на процессинге; найм трейдеров. "
     "uncertainty_reason: no_explicit_payment_term.",
     "UNCERTAIN: the text gives only a side without volumes or terms, or a payment offer relies on links/accounts rather than processing, or it recruits traders. "
     "uncertainty_reason: no_explicit_payment_term."),
]
GATE_REASONS = ("no_explicit_payment_term", "traffic_not_payments", "proxy_request", "survey_question")

# ---------------------------------------------------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------------------------------------------------
_HEADER = """\
You are an independent reviewer of automatically-extracted sales leads from a Telegram chat about high-risk payment processing (iGaming, casinos, \
sportsbooks, forex, crypto, adult). Messages are in Russian, Ukrainian, English, or mixed.

For each lead I show you, give an INDEPENDENT verdict: is this a REAL_LEAD or a MISTAKE? Apply the codebook strictly (codebook b{version}). Every rule has a \
stable id; name the ids of the rules that decided your verdict.

PRECEDENCE: the ALWAYS MISTAKE rules (B2-B13, B22, B24, B26) are checked FIRST. The ALWAYS REAL_LEAD rules and the lead definition (B1, B14-B17, B19, B21, B23) apply only if no MISTAKE rule fired, except where a rule explicitly overrides another (B19 over B9 and B12; B23 over B6 and B24)."""

_OUTPUT_FORMAT = (
    'Return strict JSON only: {"verdict": "REAL_LEAD" | "MISTAKE", "reason": "<one short sentence, English>", '
    '"uncertainty_reason": null | "<category_id>", "rules": ["<rule id>", ...]}. '
    '"rules" lists ONLY the ids of the rules that determined the verdict; the FIRST id is the decisive one; use ["none"] only if no rule fits.'
)


def _render_group(group: str) -> str:
    rules = [r for r in RULES if r["group"] == group and r["status"] == "active" and "J" in r["stages"]]
    if not rules:
        return ""
    lines = [f"=== {GROUP_TITLES[group]} ==="]
    for r in rules:
        lines.append(f"[{r['id']}] {r['en']}")
    return "\n".join(lines)


def render_uncertainty() -> str:
    lines = [
        "=== UNCERTAINTY ASSESSMENT ===",
        "After deciding your verdict, assess whether you are confident. Check the categories below. If ANY applies, set uncertainty_reason to the matching "
        "category ID (string). If none applies, set it to null. Pick ONE reason: the most relevant. uncertainty_reason is INDEPENDENT of your verdict: it "
        "flags operator review, not that your verdict is wrong. Do NOT set uncertainty_reason when an ALWAYS MISTAKE, ALWAYS REAL_LEAD or OVERRIDE rule fires cleanly.",
        "",
    ]
    for when in (REAL, MISTAKE):
        lines.append(f"-- When verdict = {when} --")
        for name, (v, _ru, en) in UNCERTAINTY_REASONS.items():
            if v == when:
                lines.append(f"  {name}: {en}")
        lines.append("")
    return "\n".join(lines).rstrip()


def render_judge_system() -> str:
    parts = [_HEADER.format(version=CODEBOOK_VERSION)]
    parts += [p for p in (_render_group(g) for g in "ABCD") if p]
    parts.append(render_uncertainty())
    parts.append(_OUTPUT_FORMAT)
    return "\n\n".join(parts)


def render_gate_system() -> str:
    """Gate v5 prompt generated from GATE_RULES (same content as _GATE_V5_SYSTEM)."""
    lines = [
        "You are a quality filter for a PSP (payment service provider) lead classifier.",
        "",
        "A previous LLM decided this Telegram message is a REAL_LEAD (someone seeking payment services).",
        "Your job: verify that the message EXPLICITLY mentions payment infrastructure procurement.",
        "",
    ]
    for rid, kind, _ru, en in GATE_RULES:
        lines.append(f"[{rid}] {en}")
    lines += [
        "",
        "=== OUTPUT ===",
        'Respond with ONLY a JSON object, no other text: {"certainty": "CERTAIN" or "UNCERTAIN", "uncertainty_reason": '
        '"no_explicit_payment_term" or "traffic_not_payments" or "proxy_request" or "survey_question" or null}',
        "",
        "Default to CERTAIN if an explicit payment term is present. Default to UNCERTAIN if none is present.",
    ]
    return "\n".join(lines)


USER_TEMPLATE = """\
LEAD CANDIDATE:
  message_id: {message_id}
  @{username}  [{timestamp}]
  text: {text}

EXTRACTOR's claim:
  lead_type: {lead_type}
  intent: {intent}
  interest_level: {interest_level}
  vertical: {vertical}
  geo: {geo}
  payment_methods_mentioned: {methods}
  evidence_quote: {evidence_quote}
  rationale: {rationale}

Step 1: decide verdict (REAL_LEAD or MISTAKE).
Step 2: check the UNCERTAINTY ASSESSMENT categories in your instructions.
  If any category matches -> set uncertainty_reason to that category_id.
  If none match, or if an ALWAYS MISTAKE / ALWAYS REAL_LEAD / OVERRIDE rule fired clearly -> null.

Return JSON:
{{
  "verdict": "REAL_LEAD" | "MISTAKE",
  "reason": "<one short sentence, English>",
  "uncertainty_reason": null | "<category_id>",
  "rules": ["<rule id>", ...]
}}"""


def format_reason(rules: list[str] | None, reason: str | None) -> str:
    ids = [str(x).strip() for x in (rules or []) if str(x).strip() and str(x).strip().lower() != "none"]
    return f"[bb{CODEBOOK_VERSION}] {', '.join(ids) or 'none'}: {(reason or '').strip()}"


def export_csv() -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["id", "group", "verdict", "ru", "en", "status"])
    for r in RULES:
        w.writerow([r["id"], r["group"], r["verdict"], r["ru"], r["en"], r["status"]])
    for name, (v, ru, en) in UNCERTAINTY_REASONS.items():
        w.writerow([f"U:{name}", "U", v, ru, en, "active"])
    for rid, kind, ru, en in GATE_RULES:
        w.writerow([rid, "G", kind, ru, en, "active"])
    return buf.getvalue()


def render_markdown_ru() -> str:
    out = [f"# Кодбук buyer, версия {CODEBOOK_VERSION}", ""]
    for g in "ABCD":
        rs = [r for r in RULES if r["group"] == g]
        if rs:
            out += [f"## {g}. {GROUP_TITLES_RU[g]}", ""] + [f"- **{r['id']}** ({r['verdict']}): {r['ru']}" for r in rs] + [""]
    out += ["## Причины неуверенности судьи (uncertainty_reason)", ""]
    out += [f"- **{n}** (при {v}): {ru}" for n, (v, ru, _en) in UNCERTAINTY_REASONS.items()] + [""]
    out += ["## Gate v5 (certainty)", ""] + [f"- **{rid}** ({kind}): {ru}" for rid, kind, ru, _en in GATE_RULES] + [""]
    out += ["## Известные противоречия", ""]
    out += [f"- **{a}** [{c}]: {b}" for a, b, c in KNOWN_CONFLICTS]
    return "\n".join(out)


if __name__ == "__main__":
    import sys
    what = sys.argv[1] if len(sys.argv) > 1 else "prompt"
    print({"prompt": render_judge_system, "gate": render_gate_system, "csv": export_csv, "md": render_markdown_ru}[what]())
