"""PSP-provider codebook (single source of truth for the provider judge).

The judge prompt (PROVIDER_JUDGE_PROMPT=codebook_v4), the table that is shared with the reviewer (CSV for the
Google sheet) and the Russian version used by annotators are all generated from RULES below.

Rules for editing:
  * rule ids are stable: never renumber or reuse an id; a retired rule gets status="retired";
  * any change to the meaning of a rule bumps CODEBOOK_VERSION and is logged in CODEBOOK_CHANGELOG;
  * flag="W" marks rules whose reading of the reviewer's decisions is not yet confirmed.

Judge output: {"verdict": "LEAD|UNCERTAIN|NOT_LEAD", "rules": ["17", "10"], "reason": "..."}; it is stored in
judge_reason as "[cb4] 17, 10: reason" (first rule is the decisive one).
"""
from __future__ import annotations

import csv
import io

CODEBOOK_VERSION = "4"

CODEBOOK_CHANGELOG = [
    ("4r3", "2026-11-30", "Rule 0b: 'трафик' MAY mean payment volume, decide by context (not an absolute equivalence)."),
    ("4r2", "2026-11-30", "Clarifications after the dev regression: direction decides for traffic (0a vs 0b/7/24), self-introductions (8 vs 28), 'no KYC' scope (10), explicit markers in 15. No change of the reviewer decisions."),
    ("4", "2026-11-30", "Based on v0.3 + reviewer decisions of week 2026-W48 (cash-out / accounts / carding are not providers; "
                        "words of the reviewer win over per-card marks; strict on scam)."),
]

L, N, U = "LEAD", "NOT_LEAD", "UNCERTAIN"
SEE = "SEE"   # verdict depends on conditions spelled out in the rule text

# id, group, verdict, reason, ru, en, example, flag, status
_R = [
    # ---- A. who is the author -------------------------------------------------------------------------------
    ("0", "A", N, "buyer",
     "Мерчант ищет PSP / метод / эквайринг.",
     "The author SEEKS a PSP, payment method or acquiring (a merchant / buyer: 'looking for', 'need').",
     "ищем метод по Бразилии", "", "active"),
    ("0a", "A", L, "",
     "Автор ищет мерчантов или объёмы по методам, готов забирать любой объём, называет ставки по методам (НСПК, БТ ПДФ, СБП+С2С): у него есть обработка, нужен поток. "
     "Если «ищем провайдеров и мерчантов» без ставок и объёмов, это правило 6. "
     "Решает направление: PSP / платёжное решение / агрегатор, который ИЩЕТ трафик, объём или мерчантов («PSP ищет трафик», «Нужен трафик по БТ PDF, мы платёжное решение»), это LEAD; правила 0b и 7 только когда автор ПРОДАЁТ трафик.",
     "The author looks for merchants / volume by method, is ready to take any volume or names rates per method: it HAS processing and needs flow (provider side). "
     "'Looking for providers and merchants' with no rates or volumes is rule 6. "
     "DIRECTION DECIDES: a PSP / 'payment solution' / aggregator that LOOKS FOR or NEEDS traffic, volume or merchants "
     "('PSP ищет трафик', 'Нужен трафик по БТ PDF, мы платёжное решение') is LEAD; rules 0b and 7 apply only when the author HAS / sells traffic.",
     "Ищем мерчантов по НСПК, Мобком… заберу любой объём", "", "active"),
    ("0b", "A", N, "buyer",
     "Русское «трафик» в платёжных чатах МОЖЕТ означать платёжный объём, а не аффилиатный трафик; зависит от контекста, всегда по контексту. "
     "Платёжный контекст (методы НСПК, СБП, ПСБ, БТ PDF, C2C, чеки, «за транзу», мерчанты, процессинг, карты) указывает на платёжный объём; "
     "гео, FTD, CPA / CRG, источники, офферы, вебмастера, медиабаинг указывают на аффилиатный трафик; если возможны оба прочтения: UNCERTAIN. "
     "Если это платёжный объём и он есть у автора («Есть трафик на ваши карты / за транзу»), пишет мерчант с потоком, который ищет обработку. Если автор сам PSP и ищет объём, это 0a.",
     "In payment chats the Russian word 'трафик' MAY mean payment volume instead of affiliate / ad traffic; it depends on the context, never assume. "
     "Payment context (methods like НСПК, СБП, ПСБ, БТ PDF, C2C, receipts, 'за транзу', merchants, processing, cards) points to payment volume; "
     "geos, FTD, CPA / CRG, sources, offers, webmasters, media buying point to affiliate traffic; if both readings are plausible: UNCERTAIN. "
     "When it is payment volume and the author HAS it ('I have traffic for your cards / per transaction'), it is a merchant with flow looking for processing. "
     "Applies only when the author HAS the traffic; if the author is itself a PSP looking for volume, see 0a.",
     "Есть очень много трафика 5-50к INR за транзу", "", "active"),
    ("6", "A", SEE, "seeking_psp_supply",
     "Набор PSP в каскад. Посредник или агрегатор со ставками и методами: LEAD. Мерчант, который ищет провайдеров под СВОЙ объём: NOT_LEAD (buyer). Если по тексту непонятно, кто автор: UNCERTAIN.",
     "Recruiting PSPs into a cascade. An intermediary / aggregator that gives rates and methods: LEAD. A merchant looking for providers for ITS OWN volume: NOT_LEAD (buyer). "
     "If the author's side is unclear: UNCERTAIN.",
     "Подключим новых провайдеров в каскад! Методы: …", "W", "active"),
    ("7", "A", N, "traffic",
     "Продаёт платёжный поток или трафик (PDF-чеки под метчинг). Только если автор ПРЕДЛАГАЕТ поток; PSP, который ищет поток, это 0a.",
     "Sells payment flow / traffic (PDF receipts for matching). Only when the author OFFERS the flow; a PSP that looks for flow is rule 0a.",
     "Есть много трафика с PDF-чеками, проставим на вашу платёжку", "", "active"),
    ("16", "A", L, "",
     "Агрегаторы, оркестраторы, реселлеры, «найдём вам эквайера», «шлюзы на продажу»: собственное предложение платёжных услуг приоритетнее посредничества. "
     "Исключение: то, что подпадает под правила 1, 2, 10, 15(а), 17, 18, 21.",
     "Aggregators, orchestrators, resellers, 'we find you an acquirer', 'gateways for sale': an own offer of payment services beats intermediary status. "
     "Exception: anything covered by rules 1, 2, 10, 15(a), 17, 18, 21.",
     "We are payment provider for LATAM… DM me", "", "active"),
    ("20", "A", N, "buyer",
     "Покупка готовых бизнес-аккаунтов кошельков (Paytm Biz, GPay Biz, PhonePe Biz).",
     "Buying ready-made business wallet accounts (Paytm Biz, GPay Biz, PhonePe Biz).",
     "We are searching for paytm gpay biz", "", "active"),
    # ---- B. P2P schemes, traders -----------------------------------------------------------------------------
    ("1", "B", N, "p2p_platform",
     "«Подключение на площадку»; набор трейдеров или команд, если названы ставки и/или страховой депозит (признак P2P-схемы).",
     "'Connecting you to [platform]'; recruiting traders / teams when rates and/or an insurance deposit are named (P2P scheme).",
     "Подключение к RosPlat. Ставки: 100-999 15%…", "", "active"),
    ("1a", "B", N, "drop",
     "Набор трейдеров или команд С реквизитами карт и номеров (эмиссия, дроп-схема).",
     "Recruiting traders / teams WITH card or phone requisites (emission, drop scheme).",
     "трейдеры с реквизитами карт и номеров", "", "active"),
    ("1b", "B", U, "trader_recruiting",
     "Набор трейдеров или команд БЕЗ ставок, депозита и реквизитов: решения нет, на ручную проверку.",
     "Recruiting traders / teams with NO rates, deposit or requisites: undecided, goes to manual review.",
     "Ищем платежных трейдеров и команды по РФ", "W", "active"),
    ("2", "B", N, "p2p_platform",
     "Посредник или тимлид, продающий доступ к чужой площадке.",
     "An intermediary / teamlead selling access to someone else's platform.",
     "Официальное подключение через штатного тимлида к Payscrow", "", "active"),
    ("3", "B", U, "rate_card_only",
     "Прайс-карта без описания сервиса (PayIn / PayOut %, объёмы, депозит).",
     "A rate card only (PayIn / PayOut %, volumes, deposit) with no description of the service.",
     "KZT-KGS PayIn 4,5%, объёмы от 5к USDT, страховой депозит 500 USDT", "", "active"),
    ("11", "B", U, "rate_card_only",
     "Выглядит как P2P («с нами зарабатывают», «выплаты ребятам»), и нельзя уверенно сказать, что это не B2B.",
     "Looks like P2P ('earn with us', payouts to 'guys') and you cannot be sure it is not B2B.",
     "Royal Finance: Pay In 4% / Payout 2%…", "", "active"),
    ("12", "B", U, "other",
     "Слово «рапира» / «rapira» (в основном P2P-платформа Rapira).",
     "The word 'rapira' (mostly the Rapira P2P platform).",
     "…рапира канал по сбп…", "", "active"),
    ("14", "B", U, "other",
     "Эскроу / «безопасные сделки» между физлицами.",
     "Escrow / 'safe deals' between private persons.",
     "Bezpieczne transakcje bez ryzyka scamu | Escrowka", "", "active"),
    # ---- C. accounts, cash-out, carding: not processing --------------------------------------------------------
    ("10", "C", N, "drop",
     "Продажа реквизитов, банковских счетов, аккаунтов, drop-счетов; счета «на ваше имя», «no KYC», «lot of UPI accounts», «bank and wallet accounts for transfers», «gateway accounts available». «No KYC» считается, только когда речь о продаваемых счетах; «No KYC» как онбординг мерчанта в рекламе PSP / шлюза не маркер.",
     "Selling requisites, bank accounts, accounts, drop accounts; accounts 'in your name', 'no KYC', 'lot of UPI accounts', 'bank and wallet accounts for transfers', 'gateway accounts available'. 'No KYC' counts only when it describes accounts that are sold; 'No KYC' as merchant onboarding inside a PSP / gateway offer is NOT an account marker.",
     "Мы предоставляем реки под Black/White различных гео", "", "active"),
    ("15", "C", SEE, "drop",
     "IBAN / vIBAN. (а) Любой маркер «на имя клиента / same-name / personal-name / account options по странам / без KYC»: всё сообщение NOT_LEAD, даже если IBAN один пункт в широком списке. "
     "(б) IBAN без маркеров, один пункт в широком PSP-списке: LEAD. (в) Банк/EMI-платформа для бизнеса (мультивалютные счета, SEPA/SWIFT): LEAD. "
     "(г) Основа предложения IBAN, маркеров нет: UNCERTAIN (accounts_based). Маркеры должны быть явными словами; business accounts вместе с MDR / ставками / settlement / платёжными ссылками это признак процессинга, применять (б).",
     "IBAN / vIBAN. (a) Any marker 'under client name / same-name / personal-name / account options per country / no KYC': whole message NOT_LEAD, even if IBAN is one item of a broad list. "
     "(b) IBAN without markers as one item in a broad PSP list: LEAD. (c) Bank / EMI platform for business (multi-currency accounts, SEPA/SWIFT): LEAD. "
     "(d) IBAN is the core offer and there are no markers: UNCERTAIN (accounts_based). Markers must be explicit words; business accounts together with MDR / rates / settlement / payment links are processing signals, use (b).",
     "Same Name IBANs; account options in Luxembourg, Canada, Malta", "", "active"),
    ("17", "C", N, "cashout",
     "Обнал и P2P-«теги»: списки Zelle / Interac / PayID / Cash App / Venmo / PayPal / Western Union / MoneyGram / Revolut / SEPA с крипто-сплитом (BTC/USDT 70/30), «24/7», «we pay first», "
     "даже если озаглавлено «PAYMENT SOLUTIONS».",
     "Cash-out / P2P 'tags': lists of Zelle / Interac / PayID / Cash App / Venmo / PayPal / Western Union / MoneyGram / Revolut / SEPA with a crypto split (BTC/USDT 70/30), '24/7', 'we pay first', "
     "even when titled 'PAYMENT SOLUTIONS'.",
     "PAYMENT SOLUTIONS 24/7 ... Zelle | Interac | Cash App ... BTC/USDT 70/30", "", "active"),
    ("18", "C", N, "carding",
     "Кардинг: 3D/2D-ссылки, CC+OTP, «credit card traffic», списки стран карт с «instant payout», «залив с гарантом», бюджет на «карже».",
     "Carding: 3D/2D links, CC+OTP, 'credit card traffic', card-country lists with 'instant payout', 'залив с гарантом', carding budget.",
     "Я предлагаю 3д/2д ссылки, мгновенную выплату", "W", "active"),
    ("19", "C", N, "services",
     "Не обработка платежей: виртуальные карты для оплаты рекламных кабинетов; «откроем вам платёжку / агрегатор / обменник»; оформление компаний и лицензии; эмиссия; "
     "помощь игрокам с верификацией и вводом-выводом на сайтах ставок.",
     "Not payment processing: virtual cards for paying ad accounts; 'we will open a payment solution / aggregator / exchanger for you'; company formation and licences; emission; "
     "helping players with verification and deposits / withdrawals on betting sites.",
     "Handle deposits and withdrawals on betting sites and help with account KYC", "", "active"),
    ("21", "C", N, "cashout",
     "«Принимаю платежи через [длинный список Zelle/Paypal/…]», «приёмки в юсе, кредитки, бизнес счета» без слов про мерчантов и обработку.",
     "'I accept payments via [long list of Zelle / PayPal / ...]', 'acceptance in the US, credit cards, business accounts' with no words about merchants or processing.",
     "Я принимаю платежи через Zelle, Paypal, E-transfer, Venmo, Western Union…", "W", "active"),
    ("22", "C", U, "accounts_based",
     "Предложение построено на ссылках или счетах, а не на процессинге; сторона названа без объёмов и условий.",
     "The offer relies on links or accounts rather than processing; the side is named without volumes or terms.",
     "", "", "active"),
    ("23", "C", N, "cashout",
     "UPI «collection account» с USDT-обменом без слов про мерчантскую обработку (API, QR для мерчантов, settlement).",
     "UPI 'collection account' with a USDT exchange and no words about merchant processing (API, merchant QR, settlement).",
     "UPI collection account with USDT exchange", "W", "active"),
    ("9a", "C", N, "cashout",
     "Обмен фиат↔USDT / OTC как ОСНОВНОЕ предложение; вывод наличных, доставка золота, в том числе если приклеено к PSP-рекламе.",
     "Fiat<->USDT exchange / OTC as the MAIN offer; cash or gold withdrawal / delivery, also when bundled with a PSP pitch.",
     "", "W", "active"),
    ("9b", "C", N, "crypto_otc",
     "Мелкий или нерегулярный обмен, обмен для физлиц.",
     "Small / irregular exchange; exchange for individuals.",
     "", "", "active"),
    # ---- D. software, ads, mixed -------------------------------------------------------------------------------
    ("4", "D", N, "recovery",
     "Любое упоминание recovery (в том числе PSP, принимающий recovery-мерчантов).",
     "Any mention of recovery (including a PSP that accepts recovery merchants).",
     "Direct Payments for Forex, Crypto & Recovery", "", "active"),
    ("5", "D", U, "software_bundle",
     "White-label софт, FX/CFD-платформа, разработка казино/ставок, где платежи функция продукта; реклама iGaming с платёжным пунктом внутри списка.",
     "White-label software, FX/CFD platform, casino / betting platform development where payments are a feature of a software product; iGaming ad with a payment item inside a list.",
     "MobiusPay White Label…", "", "active"),
    ("8", "D", L, "",
     "Короткий бренд + «платёжный партнёр» + сайт или контакт, без деталей. Это объявление компании; самопредставление человека (имя + должность) это правило 28, не 8.",
     "A short brand + 'payment partner / PSP' + site or contact, no details. This is a company announcement; a person introducing themselves with a name and job title is rule 28, not rule 8.",
     "SkyPhoenix платёжный партнёр для High-Risk", "", "active"),
    ("13", "D", L, "",
     "Краткий список платёжной инфраструктуры без глагола. Исключение: компания оформления / лицензий / M&A, у которой платежи один пункт среди многих: NOT_LEAD (services).",
     "A terse list of payment infrastructure without a verb. Exception: a company-formation / licensing / M&A firm where payments are one item among many: NOT_LEAD (services).",
     "Bank APIs TSPs PGs - UPI Intent India", "W", "active"),
    ("24", "D", SEE, "other",
     "Смешанное «трафик + платежи»: класс по главной услуге. Главное трафик, источники или медиабаинг: NOT_LEAD (traffic). Главное платежи: по остальным правилам. Не ясно: UNCERTAIN.",
     "Mixed 'traffic + payments': classify by the MAIN service. Traffic / ad sources / media buying is the main part: NOT_LEAD (traffic). Payments main: apply the other rules. Unclear: UNCERTAIN. Does not apply to a PSP that looks for traffic (rule 0a).",
     "", "W", "active"),
    ("25", "D", N, "traffic",
     "«#selling» + список гео без платёжных слов: это трафик.",
     "'#selling' + a geo list with no payment words: traffic.",
     "#selling We have geos tier 1,2 latam Asia CA DE DK", "", "active"),
    ("26", "D", N, "other",
     "Одна строка про выплаты или QR без контекста мерчанта и обработки.",
     "A one-line offer of payouts / QR with no merchant or processing context.",
     "Кому qr выплаты нужны до 10к под запрос?", "", "active"),
    # ---- E. base cases -----------------------------------------------------------------------------------------
    ("28", "E", N, "other",
     "Нет предложения: самопредставление сотрудника (имя + должность + компания) без оффера и контакта, даже если компания подписана «PSP» / «payment provider», вакансии и резюме, новости, дайджесты, вопросы, жалобы, анонсы конференций; "
     "чистая реклама (рекламные аккаунты, агентство, эскроу-группа) без платёжного пункта; клиент ищет сервис.",
     "No offer: an employee self-introduction (name + title + company) without an offer or contact, even if the company is labelled 'PSP' / 'payment provider', job posts / CVs, news, digests, questions, complaints, conference announcements; "
     "pure advertising (ad accounts, agency, escrow group) without a payment item.",
     "", "", "active"),
    ("29", "E", U, "no_payment_context",
     "«Есть решения по гео X, пишите» без слов про платежи (если не применимо правило 25).",
     "'Solutions for geo X, DM me' with no payment words at all (unless rule 25 applies).",
     "", "", "active"),
    ("30", "E", L, "",
     "Базовый случай: автор сам предлагает бизнесу платёжные услуги (PSP, эквайринг, pay-in / pay-out, платёжные шлюзы, локальные методы, платёжные ссылки, MID, расчёты, каскады), "
     "в том числе коротко. Отсутствие деталей (компания, approval rate, MCC) не повод отказывать.",
     "Base case: the author OFFERS payment services to businesses (PSP, acquiring, pay-in / pay-out, payment gateways, local methods, payment links, MIDs, settlement, cascades), "
     "including short offers. Absence of details (company, approval rate, MCC) is NOT a reason to reject.",
     "We offer payment solutions for Brazil, DM me", "", "active"),
]

RULES = [dict(zip(("id", "group", "verdict", "reason", "ru", "en", "example", "flag", "status"), r)) for r in _R]
RULE_IDS = [r["id"] for r in RULES]
assert len(set(RULE_IDS)) == len(RULE_IDS), "duplicate rule id"

GROUP_TITLES = {
    "A": "WHO IS THE AUTHOR (side of the message)",
    "B": "P2P SCHEMES, CONNECTIONS, TRADER RECRUITING",
    "C": "ACCOUNTS, CASH-OUT, CARDING AND OTHER NON-PROCESSING OFFERS",
    "D": "SOFTWARE, ADS, MIXED OFFERS",
    "E": "BASE CASES",
}
GROUP_TITLES_RU = {
    "A": "Кто автор (сторона сообщения)",
    "B": "P2P-схемы, подключения, набор трейдеров",
    "C": "Счета, обнал, кардинг и прочее, что не является обработкой",
    "D": "Софт, реклама, смешанные предложения",
    "E": "Базовые случаи",
}

PRINCIPLES_EN = """\
PRINCIPLES (apply in this order):
1. If you doubt between cash-out / account access and a real provider, answer NOT_LEAD (not UNCERTAIN). Better to lose a borderline provider than to let a scam through. \
If both are present in one message, the accounts / cash-out / carding part wins.
2. Mixed offers are classified by the MAIN service (rule 24).
3. Decide the side only from the text (never from a username or a chat name).
4. Do NOT reject by default: if the author presents payment services to businesses as THEIR OWN offer and no NOT_LEAD rule below applies, the answer is LEAD. \
Absence of details is not a reason to reject.
5. An own offer of payment services beats intermediary status (rule 16), except where rules 1, 2, 10, 15(a), 17, 18, 21 apply.
6. Between rules 1, 6 and 0a: rates + insurance deposit -> 1; rates without deposit and the author is on the provider side -> 0a; side unclear -> 6.
7. UNCERTAIN means a human will check: use it when payments are involved but you cannot say with confidence that it is a B2B processing offer, and no NOT_LEAD rule applies.
"""

_OUTPUT_FORMAT = (
    'Return strict JSON only: {"verdict": "LEAD" | "UNCERTAIN" | "NOT_LEAD", '
    '"rules": ["<rule id>", ...], "reason": "<one short sentence, English>"}. '
    '"rules" lists the ids of the codebook rules you applied; the FIRST id is the decisive one; use ["none"] only if no rule fits. '
    'ALWAYS answer with the JSON object only, with no text before or after it, even if the message looks cut off, unclear or too short: '
    'decide from what you can see and mention the problem inside "reason".'
)


def render_judge_system() -> str:
    """System prompt of the codebook_v4 judge."""
    head = (
        "You are the final reviewer in a pipeline that finds PAYMENT SERVICE PROVIDERS (PSP) in Telegram chats about "
        "high-risk payments (iGaming, forex, crypto, adult, e-commerce). An upstream model flagged this message as a "
        "possible provider offer. Give an independent verdict: LEAD, UNCERTAIN or NOT_LEAD, and name the codebook rules "
        f"you applied (codebook v{CODEBOOK_VERSION}).\n\n"
        "WHAT WE WANT: the author OFFERS payment-processing services to businesses (merchants, brands, operators): PSP, acquiring, "
        "pay-in / pay-out, gateways, local methods, payment links, MIDs, settlement, cascades. Selling access to accounts or to a "
        "money-movement channel (accounts, requisites, P2P tags, cash-out, cards) is NOT processing.\n\n"
    )
    parts = [head, PRINCIPLES_EN, "\nCODEBOOK (rule id: situation -> verdict / reason):\n"]
    for g in ("A", "B", "C", "D", "E"):
        parts.append(f"\n## {GROUP_TITLES[g]}\n")
        for r in RULES:
            if r["group"] != g or r["status"] != "active":
                continue
            if r["verdict"] == SEE:
                tail = "verdict and reason as stated in the conditions of this rule"
            else:
                tail = r["verdict"] + (f" ({r['reason']})" if r["reason"] else "")
            ex = f' e.g. "{r["example"]}"' if r["example"] else ""
            parts.append(f"[{r['id']}] {r['en']}{ex} -> {tail}\n")
    parts.append("\n" + _OUTPUT_FORMAT)
    return "".join(parts)


USER_TEMPLATE = """\
MESSAGE:
  @{username}
  text: {text}

Upstream extractor claim (may be wrong):
  confidence: {confidence}
  geo: {geo}
  methods: {methods}
  vertical: {vertical}
  company: {company}
  evidence_quote: {evidence_quote}
  rationale: {rationale}

Return JSON: {{"verdict": "LEAD" | "UNCERTAIN" | "NOT_LEAD", "rules": ["<rule id>", ...], "reason": "<one short sentence, English>"}}"""


def format_judge_reason(rules: list[str] | None, reason: str | None) -> str:
    """'[cb4] 17, 10: reason' - stored in judge_reason."""
    import re
    ids = [re.sub(r"[^0-9a-z]", "", str(x).lower()) for x in (rules or [])]
    ids = [x for x in ids if x] or ["none"]
    return f"[cb{CODEBOOK_VERSION}] {', '.join(ids)}: {(reason or '').strip()}"


def export_csv() -> str:
    """CSV for the shared sheet: id, group, verdict, reason, rule (ru), rule (en), example, flag, status."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "group", "verdict", "reason", "situation_ru", "situation_en", "example", "unconfirmed", "status", "codebook_version"])
    for r in RULES:
        w.writerow([r["id"], GROUP_TITLES_RU[r["group"]], r["verdict"], r["reason"], r["ru"], r["en"], r["example"],
                    "yes" if r["flag"] == "W" else "", r["status"], CODEBOOK_VERSION])
    return buf.getvalue()


def render_markdown_ru() -> str:
    """Russian human-readable codebook (for annotators)."""
    out = [f"# Кодбук PSP providers v{CODEBOOK_VERSION} (сгенерирован из provider_codebook.py)\n",
           "Метки: `lead` (LEAD) / `not_lead` (NOT_LEAD) / `uncertain` (UNCERTAIN, идёт на ручную проверку). "
           "⚠️ = толкование решений Антона не окончательное.\n",
           "## Принципы\n",
           "1. Сомневаешься между обналом/доступом к счетам и провайдером: `not_lead`, не `uncertain`. Если есть и то и другое, побеждает часть про счета/обнал/кардинг.\n"
           "2. Смешанное «трафик + платежи»: класс по главной услуге (правило 24).\n"
           "3. Сторону определяем только по тексту (не по нику и названию чата).\n"
           "4. Не отказывать по умолчанию: собственное предложение платёжных услуг бизнесу без применимого NOT_LEAD-правила это `lead`. Отсутствие деталей не повод отказывать.\n"
           "5. Собственное предложение приоритетнее посредничества (правило 16), кроме правил 1, 2, 10, 15(а), 17, 18, 21.\n"
           "6. Между правилами 1, 6 и 0a: ставки + страховой депозит: 1; ставки без депозита и автор на стороне провайдера: 0a; сторона неясна: 6.\n"]
    for g in ("A", "B", "C", "D", "E"):
        out.append(f"\n## {GROUP_TITLES_RU[g]}\n")
        out.append("| # | Ситуация | Метка | Причина | Пример |\n|---|---|---|---|---|\n")
        for r in RULES:
            if r["group"] == g and r["status"] == "active":
                flag = " ⚠️" if r["flag"] == "W" else ""
                lab = {"LEAD": "lead", "NOT_LEAD": "not_lead", "UNCERTAIN": "uncertain", "SEE": "по условиям"}[r["verdict"]]
                out.append(f"| {r['id']}{flag} | {r['ru']} | `{lab}` | {r['reason'] or '—'} | {r['example'] or ''} |\n")
    out.append("\nПоля: `neg_reason` для `not_lead`, `uncertainty_reason` для `uncertain` берутся из столбца «Причина». "
               "Если подходит несколько правил, главное идёт первым. Если ни одно не подходит: `none`.\n")
    return "".join(out)


if __name__ == "__main__":  # python -m PSP_providers_glossary_builder.provider_codebook [prompt|csv|md]
    import sys
    what = (sys.argv[1] if len(sys.argv) > 1 else "prompt")
    print({"prompt": render_judge_system, "csv": export_csv, "md": render_markdown_ru}[what]())
