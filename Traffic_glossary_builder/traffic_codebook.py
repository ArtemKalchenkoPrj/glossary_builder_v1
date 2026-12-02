"""Traffic codebook (single source of truth for the traffic judge / extractor rules / gate).

Everything that reads rules is generated from RULES below: the judge prompt, the extractor rule block, the table that is shared
with the reviewer (CSV for the Google sheet) and the Russian version for annotators.

Rules for editing (same as PSP_providers_glossary_builder/provider_codebook.py):
  * rule ids are stable: never renumber or reuse an id; a retired rule gets status="retired";
  * ids carry the prefix "T" so they never collide with the provider codebook;
  * any change to the meaning of a rule bumps CODEBOOK_VERSION and is logged in CODEBOOK_CHANGELOG;
  * flag="W" marks rules whose reading of the reviewer's decisions is not yet confirmed.

Source of the rules: gold/codebook_v0_6.md (old labeling codebook, still embedded in traffic_gate_prompt.py) + the reviewer's
decisions of week 2026-W48 (items P2, P3, P4, P6, P7, P8 and the UNCERTAIN rule).

Judge output:
  {"verdict": "SELLER|BUYER|UNCERTAIN|NOT_LEAD", "role": "seller|buyer|ambiguous|na", "uncertainty_reason": "...",
   "rules": ["T4", "T1"], "reason": "..."}
and it is stored in judge_reason as "[tb1] T4, T1: reason" (the first rule is the decisive one).
Extractor: the same ids, stored in rationale as "[tb1e] T4, T1: reason".
"""
from __future__ import annotations

import csv
import io
import re

CODEBOOK_VERSION = "1"

CODEBOOK_CHANGELOG = [
    ("1", "2026-12-01", "First version: gold/codebook_v0_6.md + reviewer decisions of week 2026-W48 (P2, P3, P4, P6, P7, P8, UNCERTAIN). "
                        "Media buying is a trade role, not a side (T1). Strict on junk: lose a borderline lead rather than pass junk."),
]

SELLER, BUYER, N, U = "SELLER", "BUYER", "NOT_LEAD", "UNCERTAIN"
SEE = "SEE"   # verdict depends on conditions spelled out in the rule text

# uncertainty_reason values are the ones the certainty gate already stores in the DB (gate_uncertainty_reason)
UNCERTAINTY_REASONS = ("type_unspecified", "infra", "ad_vs_payment", "offer_no_context", "sms", "role_unclear", "other")
# neg_reason values (kept from the labeling codebook)
NEG_REASONS = ("psp", "drop", "recruiting", "accounts", "spam", "recovery_scam", "technical", "vertical", "no_object", "database", "infra", "other")

# id, group, verdict, reason, ru, en, example, flag, stages ("J" judge, "E" extractor, "JE" both), status
_R = [
    # ---- A. what kind of traffic is it (domain) -------------------------------------------------------------
    ("T1", "A", SEE, "",
     "Media buying, баер, байер, MB, арбитражник, «команда» это профессия, а не сторона: они могут и покупать, и продавать трафик. "
     "Это надёжный маркер, что речь про РЕКЛАМНЫЙ трафик (не про платежи). Сторону определяют только глаголы и направление (T4, T5), а не само слово «баер».",
     "'Media buying', 'media buyer', баер / байер / MB / arbitrageur / 'team' name a TRADE ROLE, not a side: such authors may buy OR sell traffic. "
     "They are a strong marker that the message is about AD traffic (not payments). Decide the side ONLY by the verbs and the direction (T4, T5), "
     "never by the word 'buyer' / 'баер' itself.",
     "Есть баер гембла, спенды 50-90к, гео т3 -> SELLER (is the one who HAS volume)", "", "JE", "active"),
    ("T2", "A", SEE, "psp",
     "Русское «трафик» в платёжных чатах МОЖЕТ означать платёжный объём. Платёжный контекст (методы НСПК, СБП, БТ PDF, C2C, SEPA, «за транзу», мерчанты, "
     "процессинг, обработка, откупы, «локал», валюта вместо источника) без рекламных признаков: NOT_LEAD (psp, это другой пайплайн: платёжный лид/провайдер). "
     "Рекламные признаки (FTD, CPA / CRG, источники, офферы, вебмастера, вертикаль) указывают на трафик. Оба мира в одном тексте: UNCERTAIN (ad_vs_payment).",
     "Russian 'трафик' in payment chats MAY mean payment volume. Payment context (methods НСПК, СБП, БТ PDF, C2C, SEPA, 'за транзу', merchants, processing, "
     "'обработка', откупы, 'локал', a currency instead of a source) with NO ad markers: NOT_LEAD (psp: it belongs to the payment pipelines). "
     "Ad markers (FTD, CPA / CRG, sources, offers, webmasters, a vertical) point to traffic. Both worlds in one text: UNCERTAIN (ad_vs_payment). "
     "Never reject with 'this is media buying, not payments' or the reverse without checking the other domain (the reason must say which domain it is).",
     "Есть трафик 5-50к INR за транзу -> NOT_LEAD; «ищу обрабов, трафик под БТ и госки» -> UNCERTAIN", "", "JE", "active"),
    ("T3", "A", N, "vertical",
     "Фильтр вертикали: оставляем только iGaming и смежное (казино, беттинг, свипы) и forex и смежное (FX, бинарки, крипто-инвест). "
     "NOT_LEAD, только когда текст ЯВНО про другую нишу или про бизнес вообще: маркетинг «для бизнеса», B2B/B2C лидген, e-commerce, нутра / ecom-офферы, фриланс, рассылки без ниши. "
     "Короткие сообщения в арбитражных чатах без названной ниши НЕ отклоняем: чат подразумевает iGaming / forex. "
     "Явный признак iGaming / forex (название вертикали, бренд, FTD / CRG / депозиты, хэндл forex / casino / bet) всегда оставляет лид.",
     "Vertical filter: keep only iGaming and related (casino, betting, sweeps) and forex and related (FX, binary, crypto-invest). "
     "NOT_LEAD only when the text is EXPLICITLY about another niche or about business in general: generic marketing 'for businesses', B2B/B2C lead gen, e-commerce, "
     "nutra / ecom offers, freelance, messenger mailings with no niche. Do NOT reject short messages in arbitrage chats that simply name no niche "
     "('залью любой трафик', 'ищу трафик на Египет', '#wtb Georgia'): the chat implies iGaming / forex. "
     "An explicit iGaming / forex cue (vertical name, casino / broker brand, FTD / CRG / deposits, a handle like *forex* / *casino* / *bet*) always keeps the lead.",
     "Лиды для B2B-услуг, нутра-оффер, e-commerce трафик -> NOT_LEAD", "W", "JE", "active"),

    # ---- B. side of the author ------------------------------------------------------------------------------
    ("T4", "B", SELLER, "",
     "Продавец (TRAFFIC_PROVIDER): автор ПРЕДЛАГАЕТ трафик или у него есть объём, и он ищет оффер / бренд / рекла под свой трафик: «залью», «есть трафик», "
     "«traffic available», «live FTD», «можем дейли N рег», «есть баер, спенды», «ищу офферы на [гео]», «ищу прямых реклов», «ищем прод / самопис / оффер от прямого рекла», "
     "«looking for direct brokers to bring our traffic». Аффилиат, который ищет оффер под свой трафик, это продавец. LIVE-поток лидов / FTD (регулярно, CPA / CPL) тоже продавец; "
     "готовый файл лидов / FTD-база это T11 (не лид).",
     "SELLER (TRAFFIC_PROVIDER): the author OFFERS traffic or has volume and looks for an offer / brand / advertiser FOR it: 'залью', 'есть трафик', 'traffic available', "
     "'live FTD', 'можем дейли N рег', 'есть баер, спенды', 'ищу офферы на [geo]', 'ищу прямых реклов', 'ищем прод / самопис / оффер от прямого рекла', "
     "'looking for direct brokers to bring our traffic'. An affiliate looking for an offer for its own traffic is a SELLER. A LIVE flow of leads / FTDs (regular, CPA / CPL) is a SELLER too; "
     "a ready file of leads / an FTD base is T11 (not a lead).",
     "Ищу офферы на Бразилию, можем дейли 50 рег", "", "JE", "active"),
    ("T5", "B", BUYER, "",
     "Покупатель (TRAFFIC_LEAD): автор ИЩЕТ трафик: «#buying», «#searching … traffic», «#wtb», «кто льёт?», «нужен трафик», «offers with big cap to push», "
     "сеть / бренд с офферами, зовущие аффилиатов («affiliate-сеть, 600+ офферов»), «ищем вебов / байеров / команды», «посоветуйте площадку с [источник] трафиком». "
     "Прямой рекламодатель / казино / сеть, который ищет трафик и предлагает условия (CPA / RevShare / Hybrid) вебмастерам, это покупатель.",
     "BUYER (TRAFFIC_LEAD): the author LOOKS FOR traffic: '#buying', '#searching … traffic', '#wtb', 'кто льёт?', 'нужен трафик', 'offers with big cap to push', "
     "a network / brand with offers inviting affiliates ('affiliate-сеть, 600+ офферов'), 'ищем вебов / байеров / команды', 'посоветуйте площадку с [source] трафиком'. "
     "A direct advertiser / casino / network that seeks traffic and offers terms (CPA / RevShare / Hybrid) to webmasters is a BUYER.",
     "Прямой рекл Gambling, ищем трафик на Tier-1, RevShare / CPA / Hybrid", "", "JE", "active"),
    ("T6", "B", SEE, "",
     "Сторону решает направление трафика, а не слово CPA и не слово «баер». Цена CPA в тексте это то, что платит ИЩУЩИЙ трафик. "
     "Если автор продаёт трафик, а покупатель его ищет, смотри глагол: предлагает или ищет. Не выводи сторону из ника или названия чата.",
     "The DIRECTION of the traffic decides the side, not the word CPA and not the word 'buyer'. A CPA price in the text is what the party that SEEKS traffic pays. "
     "Look at the verb: offers or looks for. Never infer the side from a username or a chat name.",
     "Ищем вебов, CPA 40$ -> BUYER (CPA is the price it pays)", "", "JE", "active"),
    ("T7", "B", U, "role_unclear",
     "Роль неясна или автор и покупает, и продаёт (сеть, агентство, посредник, двусторонние объявления, «ищем партнёров» без направления): UNCERTAIN (role_unclear). "
     "Если сторона неясна и при этом нет названного предмета, это T17 (NOT_LEAD), а не T7.",
     "The role is unclear or the author both buys and sells (a network, an agency, an intermediary, two-sided posts, 'looking for partners' with no direction): "
     "UNCERTAIN (role_unclear). If the side is unclear AND no object is named, it is T17 (NOT_LEAD), not T7.",
     "Сеть: «принимаем трафик и отдаём трафик, работаем с вебами и брендами»", "", "JE", "active"),

    # ---- C. not a traffic deal ------------------------------------------------------------------------------
    ("T8", "C", N, "recruiting",
     "Найм и вакансии: набор баеров / арбитражников в команду (зарплата, % с профита, remote, бонусная система), CV, «ищу команду»; медиабаер, который продаёт свои часы "
     "(«$20/день + рекламный бюджет»); набор трейдеров / обрабов на платёжную площадку. "
     "Вакансия определяется условиями найма: зарплата, % с профита, remote, график, «в команду», бонусы, продажа своих часов. "
     "Но «ищем арбитражные команды / вебмастеров» и «ищу баера на ТТ под мой оффер» без условий найма это ПОКУПАТЕЛЬ (T5), а не вакансия.",
     "Hiring and vacancies: recruiting media buyers / arbitrageurs into a team (salary, % of profit, remote, bonus system), CVs, 'looking for a team'; a media buyer selling their own hours "
     "('$20/day + ad budget'); recruiting traders / processors for a payment platform. "
     "A vacancy is defined by hiring terms: salary, % of profit, remote, schedule, 'in the team', bonuses, selling own hours. "
     "BUT 'ищем арбитражные команды / вебмастеров' and 'ищу баера на ТТ под мой оффер' with no hiring terms is a BUYER (T5), not a vacancy.",
     "Нужны баеры в команду, remote, % с профита", "", "JE", "active"),
    ("T9", "C", N, "accounts",
     "Услуги вокруг трафика, а не сам трафик: настройка рекламных кабинетов, продажа / аренда аккаунтов, БМ / БЦ, антидетект, курсы, продвижение Telegram, аудит / консалтинг по рекламе, "
     "одиночные инструменты (трекер, антибот). Если рядом есть настоящее предложение трафика с гео / источниками, это лид (бандл: T21).",
     "Services around traffic, not traffic itself: ad-account setup, selling / renting accounts, BM / BC, antidetect, courses, Telegram promotion, ad audit / consulting, "
     "single tools (tracker, antibot). If a real traffic offer with geos / sources sits next to it, it is a lead (bundle: T21).",
     "Фармленные FB аккаунты, антидетект, курс по арбитражу", "", "JE", "active"),
    ("T10", "C", N, "infra",
     "Инфраструктура и инструменты вместо трафика (решение Антона): клоакинг / клокинг / маскировка, антибот, прокси, антидетект, SIM / OTP, SMS-маршруты и шлюзы, софт для рассылок, хостинг, "
     "полное решение «под ключ» как ГЛАВНЫЙ продукт: NOT_LEAD (infra). Нас интересует тот, кто даёт сам рекламный ТРАФИК (площадки, медиабаинг, SEO, пуши, инфлюенсеры, CPA / CPL). "
     "Услуги, прикреплённые к предложению трафика через площадки (настройка, сопровождение, запуск), это не инфраструктура. Если в одном тексте и инструмент, и настоящий трафик, это T21.",
     "Infrastructure and tools instead of traffic (reviewer decision): cloaking / masking, antibot, proxies, antidetect, SIM / OTP, SMS routes and gateways, mailing software, hosting, "
     "a full turnkey solution as the MAIN product: NOT_LEAD (infra). We want the author who gives the ad TRAFFIC itself (platforms, media buying, SEO, push, influencers, CPA / CPL). "
     "Services attached to a traffic offer via platforms (setup, support, campaign launch) are not infra. A tool AND real traffic in one text is T21.",
     "Клоака под FB, антибот, соберу проект под ключ: аккаунты, клоака, лендинги", "", "JE", "active"),
    ("T11", "C", N, "database",
     "Базы данных вместо трафика (решение Антона): статический набор контактов, который отдают один раз: «выгрузка», «базы», «папки», «selling data», ready / fresh FTD без LIVE, bank / WhatsApp / phone leads, "
     "сегменты аудитории, лиды пакетами по количеству (5K / 10K) или с форматом выдачи (Excel / CSV), метки давности, утечки, базы под SMS / email: NOT_LEAD (database), "
     "даже если в списке встречается слово «трафик» или рядом CPA. LIVE-поток (регулярно, CPA / CPL, платформа или источник) это трафик. "
     "Если предлагают и поток, и базу как продукты («live traffic and databases») и поток описан конкретно (площадка, источник, модель), это лид (T4), как в traffic_type; "
     "если «Traffic» просто слово в перечне рядом с Databases / Data без деталей потока, это UNCERTAIN (T21). "
     "Слово «leads» само по себе ничего не решает: базой его делает маркер (выгрузка, папки, готовая / свежая база, пакеты по количеству, формат выдачи). «Warm traffic / leads» без таких маркеров не база.",
     "Databases instead of traffic (reviewer decision): a static set of contacts delivered once: 'выгрузка', 'базы', 'папки', 'selling data', ready / fresh FTD without LIVE, bank / WhatsApp / phone leads, "
     "audience segments, leads sold by quantity (5K / 10K) or with a delivery format (Excel / CSV), collection time-stamps, leaks, SMS / email bases: NOT_LEAD (database), "
     "even if the word 'traffic' appears or CPA is next to it. A LIVE flow (regular, CPA / CPL, a platform or a source) is traffic. "
     "If both a flow and a base are offered as products ('live traffic and databases') and the flow is described concretely (platform, source, model), it is a lead (T4), as in traffic_type; "
     "if 'Traffic' is just a word in a list next to Databases / Data with no details of the flow, it is UNCERTAIN (T21). "
     "The word 'leads' alone decides nothing: a marker makes it a base (export, folders, ready / fresh base, quantity packages, delivery format). 'Warm traffic / leads' with no such marker is not a base.",
     "Selling fresh FTD base, Excel, 10K leads; bank data, WhatsApp data", "", "JE", "active"),
    ("T12", "C", N, "recovery_scam",
     "Recovery и скам-данные: recovery-базы, «invest recovery», ex-dep, украденные данные, фейк-крипта, black ad. Любой бандл, где есть recovery / ex-dep данные: NOT_LEAD, даже если рядом CPL / live traffic.",
     "Recovery and scam data: recovery databases, 'invest recovery', ex-dep, stolen data, fake crypto, black ad. Any bundle that contains recovery / ex-dep data: NOT_LEAD even next to CPL / live traffic.",
     "Recovery data, ex-dep, CPL leads", "", "JE", "active"),
    ("T13", "C", N, "drop",
     "Дроп-схемы и кардинг: «залив чеков», ферма, КА, госки, ХЧ / хайчеки, неттинг, овердрафт, «страховой депозит», прайсы в рублях с процентами, «залив с гарантом», "
     "бюджет на карже («рекламный бюджет карж», «льём на карже») даже у продавца трафика; CC + OTP; казино-схемы выплат по ставке X%.",
     "Drop schemes and carding: 'залив чеков', farm, КА, госки, ХЧ / highchecks, netting, overdraft, 'страховой депозит', price lists with small RUB amounts and %, 'залив с гарантом', "
     "carding budgets ('рекламный бюджет карж', 'льём на карже') even for a traffic seller; CC + OTP; casino payout schemes at a fixed X%.",
     "Льём на карже, ферма, залив чеков 12%", "", "JE", "active"),
    ("T14", "C", N, "accounts",
     "Покупка аккаунтов и регистраций: KYC- и беттинг-аккаунты, регистрации по ссылке, фарм регистраций казино, банковские дропы («нужен сбер гео»), WTS + перечень платформ.",
     "Buying accounts and registrations: KYC / betting accounts, registrations by link, casino registration farming, bank drops ('нужен сбер гео'), WTS + a list of platforms.",
     "WTB KYC BETTING, возьму на регистрацию казино", "", "JE", "active"),
    ("T15", "C", N, "spam",
     "Рассылки и парсинг как услуга: «рассылка по чатам» с прайсом, парсинг чатов, спам-сервисы.",
     "Mailings and parsing as a service: 'рассылка по чатам' with a price list, chat parsing, spam services.",
     "Рассылка по 500 чатам, цена 30$", "", "JE", "active"),
    ("T16", "C", N, "technical",
     "Технический трафик: DDoS, bandwidth, API, боты, сетевая нагрузка.",
     "Technical traffic: DDoS, bandwidth, API, bots, network load.",
     "Bandwidth 10Gbps, anti-DDoS", "", "JE", "active"),
    ("T17", "C", N, "no_object",
     "Нет предмета и нет стороны: ни трафика (источник, гео, модель, вертикаль), ни метода, и не сказано, покупают или продают. «Ищем партнёров, гемблинг», «открыты к партнёрствам», "
     "«ищу контакты аффменеджеров», голый бренд без пояснения («Ищу прямого рекла 1хbet. Гео тир 2-3», непонятно: трафик или платежи), «площадка с трафиком + откупы / страховой» "
     "(P2P-площадка). ПРИОРИТЕТ: T17 сильнее T4, T5 и T7. Признак: в тексте нет НИ слова про трафик, лиды, офферы, CPA / FTD, источник, модель оплаты или вертикаль (казино, гемблинг, форекс), "
     "есть только бренд / «партнёры» / гео. Не задевай «ищу прямых реклов / офферы на [гео]» с такими словами (например «гембла, ищу реклов, сорс ФБ»): это продавцы (T4).",
     "No object and no side: neither traffic (source, geo, model, vertical) nor a method is named, and it is not said whether the author buys or sells. 'Ищем партнёров, гемблинг', "
     "'открыты к партнёрствам', 'ищу контакты аффменеджеров', a bare brand with no explanation ('Ищу прямого рекла 1хbet. Гео тир 2-3': traffic or payments is unclear), "
     "'площадка с трафиком + откупы / страховой' (a P2P platform). PRIORITY: T17 beats T4, T5 and T7. The sign: the text has NOT ONE word about traffic, leads, offers, CPA / FTD, a source, "
     "a pay model or a vertical (casino, gambling, forex); only a brand / 'partners' / a geo. Do NOT touch 'ищу прямых реклов / офферы на [geo]' that carry such words "
     "(e.g. 'гембла, ищу реклов, сорс ФБ'): those are SELLERS (T4).",
     "Открыты к партнёрствам, гемблинг", "W", "JE", "active"),
    ("T18", "C", N, "other",
     "Болтовня, жалобы на баны, вопросы без сделки, новостные репосты («Кабанчик принёс сплетню»), каталожные карточки без предложения. "
     "Если вообще нет сигнала про трафик или аффилейт (слово «трафик», CPA / FTD / офферы / вебмастера, продажа лидов): NOT_LEAD, а не UNCERTAIN.",
     "Chatter, complaints about bans, questions with no deal, news reposts, catalog cards with no offer. "
     "If there is no signal about traffic or affiliates at all (the word 'traffic', CPA / FTD / offers / webmasters, selling leads): NOT_LEAD, not UNCERTAIN.",
     "Кто знает, как обойти бан в FB?", "", "JE", "active"),

    # ---- D. borderline: a human decides ---------------------------------------------------------------------
    ("T19", "D", U, "type_unspecified",
     "Трафик упомянут, но не сказано, какой (рекламный или платёжный): «Есть трафик на узб гео», «Мы принимаем трафик из CH, DE, ES». Нет ни источника, ни вертикали, ни терминологии аффилейта.",
     "Traffic is mentioned but not which kind (ad or payment): 'Есть трафик на узб гео', 'Мы принимаем трафик из CH, DE, ES'. No source, no vertical, no affiliate terminology.",
     "Есть трафик на узб гео", "", "J", "active"),
    ("T20", "D", U, "offer_no_context",
     "«Ищу оффер» без терминологии аффилейта и без слова про трафик. Если рядом CPA, FTD, вебмастера: это лид (T4).",
     "'Ищу оффер' with no affiliate terminology and no word about traffic. If CPA, FTD or webmasters are next to it, it is a lead (T4).",
     "Ищу оффер", "", "J", "active"),
    ("T21", "D", U, "infra",
     "Смесь: в одном тексте и инструмент / аккаунты / база (T9, T10, T11), и настоящее предложение трафика с площадкой, источником или моделью CPA / CPL; "
     "агентство, продающее медиабаинг вместе с платёжными услугами (OTC, USDT): UNCERTAIN (infra; для агентства с платежами ad_vs_payment). "
     "Если трафика как продукта нет, а есть только инструмент, аккаунты или база, это NOT_LEAD (T9, T10, T11).",
     "A mix: one text with both a tool / accounts / a base (T9, T10, T11) and a real traffic offer with a platform, a source or a CPA / CPL model; "
     "an agency that sells media buying together with payment services (OTC, USDT): UNCERTAIN (infra; ad_vs_payment for the agency with payments). "
     "If traffic is NOT offered as a product and there is only a tool, accounts or a base, it is NOT_LEAD (T9, T10, T11).",
     "Продаю FB трафик по CPA и ещё клоаку и аккаунты", "", "J", "active"),
    ("T22", "D", U, "sms",
     "SMS / email-рассылки в предложении, но из текста не очевидно, что речь про рекламный трафик (SMS-платформа, маршруты, Webmail / SMTP, «у бренда есть email / SMS» как условие): UNCERTAIN (sms). "
     "Если прямо сказано, что продают или ищут SMS-трафик или рекламный трафик, это лид.",
     "SMS / email mailings in the offer, but it is not obvious from the text that it is about ad traffic (an SMS platform, routes, Webmail / SMTP, 'the brand has email / SMS' as a condition): UNCERTAIN (sms). "
     "If it is said directly that SMS traffic or ad traffic is sold or sought, it is a lead.",
     "#wts Webmail, Office Smtp, Email leads, SMS leads", "", "J", "active"),
    ("T23", "D", U, "other",
     "Пограничные случаи, где есть реальный сигнал про трафик, но он неоднозначен, и ни одно правило NOT_LEAD не подходит: UNCERTAIN, пусть решает оператор. "
     "Но между мусором (вакансия, аккаунты, данные, платежи) и лидом выбирай NOT_LEAD, а не UNCERTAIN.",
     "Borderline cases with a real traffic signal that is ambiguous and no NOT_LEAD rule fits: UNCERTAIN, let the operator decide. "
     "But between junk (vacancy, accounts, data, payments) and a lead choose NOT_LEAD, not UNCERTAIN.",
     "", "", "J", "active"),

    # ---- E. base cases --------------------------------------------------------------------------------------
    ("T24", "E", SEE, "",
     "Основной случай лида: есть интент купить или продать РЕКЛАМНЫЙ трафик / лиды / FTD и очевидный признак: источник (SEO, FB, PPC, push, native, in-app), вертикаль (казино, гемблинг, форекс, крипто), "
     "терминология аффилейта (CPA, CPL, CRG, RevShare, FTD, офферы, арбитраж, вебмастера) или прямое «залью / лью трафик». Объявление о наличии трафика тоже лид без слова «продаю». "
     "Гео само по себе ничего не определяет. Сторону даёт T4 / T5.",
     "The main lead case: an intent to buy or sell AD traffic / leads / FTDs plus an obvious marker: a source (SEO, FB, PPC, push, native, in-app), a vertical (casino, gambling, forex, crypto), "
     "affiliate terminology (CPA, CPL, CRG, RevShare, FTD, offers, arbitrage, webmasters) or a direct 'залью / лью трафик'. Announcing available traffic is a lead even without the word 'sell'. "
     "A geo alone decides nothing. The side comes from T4 / T5.",
     "Crypto traffic available, geo DE AT, CPL", "", "JE", "active"),
]

RULES = [dict(zip(("id", "group", "verdict", "reason", "ru", "en", "example", "flag", "stages", "status"), r)) for r in _R]
RULE_IDS = [r["id"] for r in RULES]
assert len(set(RULE_IDS)) == len(RULE_IDS), "duplicate rule id"

GROUP_TITLES = {
    "A": "WHAT KIND OF TRAFFIC (ad traffic vs payments, vertical)",
    "B": "SIDE OF THE AUTHOR (seller / buyer)",
    "C": "NOT A TRAFFIC DEAL",
    "D": "BORDERLINE (a human decides)",
    "E": "BASE CASE",
}
GROUP_TITLES_RU = {
    "A": "Какой трафик (рекламный или платёжный, вертикаль)",
    "B": "Сторона автора (продавец / покупатель)",
    "C": "Это не сделка по трафику",
    "D": "Пограничные случаи (решает человек)",
    "E": "Основной случай",
}

PRINCIPLES_EN = """\
PRINCIPLES (apply in this order):
1. STRICT ON JUNK. If you doubt between junk (a vacancy, accounts or tools, data lists, payments, drops / carding, recovery) and a lead, answer NOT_LEAD, not UNCERTAIN. \
Better to lose a borderline lead than to let junk through. If junk and a real traffic offer are in one message, the junk part wins, except bundles that rule T21 sends to UNCERTAIN.
   We want the author who gives AD TRAFFIC itself (media buying, platforms, SEO, push, influencers, CPA / CPL). Cloaking / infrastructure (T10) and databases (T11) are not traffic.
2. UNCERTAIN is for the SIDE or the KIND of traffic being unclear while the text clearly deals with advertising traffic. It is not a dump for junk.
3. Media buying is a profession, not a side (T1). The side comes from the direction of the traffic (T4, T5, T6), never from a single word.
4. Decide only from the text (never from a username or a chat name). Short messages in arbitrage chats with no niche named are NOT rejected (T3).
5. "Трафик" in payment chats may mean payment volume (T2). Before rejecting, check the other domain and name it in the reason.
"""

_OUTPUT_FORMAT = (
    'Return strict JSON only: {"verdict": "SELLER" | "BUYER" | "UNCERTAIN" | "NOT_LEAD", "role": "seller" | "buyer" | "ambiguous" | "na", '
    '"uncertainty_reason": "' + "|".join(UNCERTAINTY_REASONS) + '|none", "rules": ["<rule id>", ...], "reason": "<one short sentence, English>"}. '
    '"role" is filled whenever the side is visible, even for UNCERTAIN; "uncertainty_reason" only for UNCERTAIN, otherwise "none". '
    '"rules" lists ONLY the ids of the codebook rules that determined the verdict and the side; the FIRST id is the decisive one. '
    'Do not list a rule that merely confirms nothing is wrong (for example T3 when the vertical is fine, or T24 for an ordinary lead); use ["none"] only if no rule fits. '
    'ALWAYS answer with the JSON object only, with no text before or after it, even if the message looks cut off, unclear or too short: '
    'decide from what you can see and mention the problem inside "reason".'
)


def _tail(r: dict) -> str:
    if r["verdict"] == SEE:
        return "verdict and reason as stated in the conditions of this rule"
    return r["verdict"] + (f" ({r['reason']})" if r["reason"] else "")


def _render_rules(stage: str) -> str:
    parts = []
    for g in ("A", "B", "C", "D", "E"):
        rows = [r for r in RULES if r["group"] == g and r["status"] == "active" and stage in r["stages"]]
        if not rows:
            continue
        parts.append(f"\n## {GROUP_TITLES[g]}\n")
        for r in rows:
            ex = f' e.g. "{r["example"]}"' if r["example"] else ""
            parts.append(f"[{r['id']}] {r['en']}{ex} -> {_tail(r)}\n")
    return "".join(parts)


def render_judge_system() -> str:
    """System prompt of the codebook judge (TRAFFIC_JUDGE_PROMPT=codebook_v1)."""
    head = (
        "You are the final reviewer in a pipeline that finds AFFILIATE / AD TRAFFIC deals (buying or selling traffic, leads, FTDs) in Telegram chats about "
        "iGaming, forex and payments. An upstream model flagged this message as a possible traffic deal. Give an independent verdict: "
        "SELLER (the author offers traffic or looks for an offer for their own traffic), BUYER (the author looks for traffic), UNCERTAIN or NOT_LEAD, "
        f"and name the codebook rules you applied (codebook v{CODEBOOK_VERSION}). Do not simply confirm the upstream claim: it may be wrong about the side and about whether this is a traffic deal at all.\n\n"
    )
    return head + PRINCIPLES_EN + "\nCODEBOOK (rule id: situation -> verdict / reason):\n" + _render_rules("J") + "\n" + _OUTPUT_FORMAT


def render_extractor_rules() -> str:
    """Rule block for the extractor prompt (side and domain rules only; ids go to rationale as '[tb1e] T4, T1: ...')."""
    return (
        "CODEBOOK RULES (use them to set is_lead and lead_type; media buying is a profession, not a side):\n"
        + _render_rules("E")
        + '\nIn "rules" return the ids of the rules you applied (the first one is decisive), e.g. ["T4", "T1"].\n'
    )


USER_TEMPLATE = """\
MESSAGE:
  @{username}
  text: {text}

Upstream extractor claim (may be wrong):
  lead_type: {lead_type}
  confidence: {confidence}
  vertical: {vertical}
  traffic_source: {traffic_source}
  geo: {geo}
  evidence_quote: {evidence_quote}
  rationale: {rationale}

Return JSON only."""


def format_reason(rules: list[str] | None, reason: str | None, *, stage: str = "j") -> str:
    """'[tb1] T4, T1: reason' for judge_reason ('[tb1e] ...' for the extractor rationale)."""
    ids = [re.sub(r"[^0-9a-z]", "", str(x).lower()) for x in (rules or [])]
    ids = [("t" + x if x.isdigit() else x).upper() for x in ids if x] or ["none"]
    tag = f"tb{CODEBOOK_VERSION}" + ("e" if stage == "e" else "")
    return f"[{tag}] {', '.join(ids)}: {(reason or '').strip()}"


def export_csv() -> str:
    """CSV for the shared sheet: id, group, verdict, reason, situation (ru), situation (en), example, flag, stages, status."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "group", "verdict", "reason", "situation_ru", "situation_en", "example", "unconfirmed", "stages", "status", "codebook_version"])
    for r in RULES:
        w.writerow([r["id"], GROUP_TITLES_RU[r["group"]], r["verdict"], r["reason"], r["ru"], r["en"], r["example"],
                    "yes" if r["flag"] == "W" else "", r["stages"], r["status"], CODEBOOK_VERSION])
    return buf.getvalue()


def render_markdown_ru() -> str:
    """Russian human-readable codebook (for annotators)."""
    out = [f"# Кодбук traffic v{CODEBOOK_VERSION} (сгенерирован из traffic_codebook.py)\n",
           "Метки: `SELLER` / `BUYER` (лид, сторона) / `NOT_LEAD` / `UNCERTAIN` (лид, идёт на ручную проверку). ⚠️ = толкование решений Антона не окончательное.\n",
           "## Принципы\n",
           "1. Строго к мусору: сомневаешься между мусором (вакансия, аккаунты, данные, платежи, дропы, recovery) и лидом, ставь `NOT_LEAD`, а не `UNCERTAIN`.\n"
           "2. `UNCERTAIN` только когда неясны сторона или вид трафика, а текст явно про рекламный трафик.\n"
           "3. Media buying это профессия, а не сторона: сторону определяет направление трафика (T4, T5, T6).\n"
           "4. Решаем только по тексту. Короткие сообщения в арбитражных чатах без ниши не отклоняем (T3).\n"
           "5. «Трафик» в платёжных чатах может быть платёжным объёмом (T2): перед отказом проверь другой домен и назови его в причине.\n"]
    for g in ("A", "B", "C", "D", "E"):
        out.append(f"\n## {GROUP_TITLES_RU[g]}\n")
        out.append("| # | Ситуация | Метка | Причина | Пример |\n|---|---|---|---|---|\n")
        for r in RULES:
            if r["group"] == g and r["status"] == "active":
                flag = " ⚠️" if r["flag"] == "W" else ""
                lab = {"SELLER": "seller", "BUYER": "buyer", "NOT_LEAD": "not_lead", "UNCERTAIN": "uncertain", "SEE": "по условиям"}[r["verdict"]]
                out.append(f"| {r['id']}{flag} | {r['ru']} | `{lab}` | {r['reason'] or '—'} | {r['example'] or ''} |\n")
    return "".join(out)


if __name__ == "__main__":  # python -m Traffic_glossary_builder.traffic_codebook [prompt|extractor|csv|md]
    import sys
    what = (sys.argv[1] if len(sys.argv) > 1 else "prompt")
    print({"prompt": render_judge_system, "extractor": render_extractor_rules, "csv": export_csv, "md": render_markdown_ru}[what]())
