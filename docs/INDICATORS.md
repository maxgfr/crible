# Indicators & scores reference · Référence des indicateurs

**EN** — Every score and derived metric crible computes, with its formula (in crible's
canonical field names), how to read it, and honest caveats. Every value is traceable to
its inputs, and **a missing input propagates as `NaN` — never imputed**; the snapshot's
`missing_inputs` column names the absent fields. The columns that describe the listing
today (`price_asof`, `cap_eur`, `cap_rank_global`, `top10k`, the name, the sector…) are the same
on every row of a company, whatever the fiscal year; the ratios on the price are on the latest
row alone.

**FR** — Chaque score et métrique dérivée calculés par crible, avec sa formule (dans les
noms de champs canoniques de crible), sa lecture et ses limites assumées. Chaque valeur
est traçable jusqu'à ses entrées, et **une entrée manquante se propage en `NaN` — jamais
imputée** ; la colonne `missing_inputs` du snapshot nomme les champs absents. Les colonnes qui
décrivent la ligne aujourd'hui (`price_asof`, `cap_eur`, `cap_rank_global`, `top10k`, le nom, le
secteur…) sont les mêmes sur chaque exercice ; les ratios de cours ne sont que sur le dernier.

> All formulas are verified two ways: hand-computed unit tests (`tests/test_fr003_compute.py`,
> `tests/test_fr015_ranks.py`) and an independent recomputation from the published snapshot.
> Les formules sont vérifiées de deux façons : tests unitaires main-calculés et un
> recalcul indépendant depuis le snapshot publié.

## Summary · Récapitulatif

| Field | Indicator | Range | Better · Meilleur | Flag threshold · Seuil d'alerte |
|---|---|---|---|---|
| `zmijewski_score` | Zmijewski distress | ~unbounded | lower · plus bas | `> 0` → distress |
| `ohlson_o` | Ohlson O-Score | ~unbounded | lower · plus bas | `> 0` → distress |
| `montier_c` | Montier C-Score | 0–6 | lower · plus bas | `>= 5` → aggressive |
| `magic_formula_rank` | Greenblatt magic formula | 0–100 | higher · plus haut | `>= 80` → top quintile |
| `graham_number` | Graham intrinsic value | ≥ 0 | — | compare to price |
| `graham_margin_of_safety` | vs price | ~unbounded | higher · plus haut | `> 0` → below Graham |
| `ncav` | Net current asset value | ~unbounded | higher · plus haut | `> 0` → net-net candidate |
| `ncav_to_market_cap` | NCAV / market cap | ~unbounded | higher · plus haut | `>= 1.5` → classic net-net |
| `ebitda_margin` | EBITDA / revenue | ~unbounded | higher · plus haut | — |
| `fcf_margin` | FCF / revenue | ~unbounded | higher · plus haut | — |
| `fcf_conversion` | FCF / net income | ~unbounded | higher · plus haut | `< 1` → weak cash conversion |
| `dividend_coverage` | earnings / dividends | ~unbounded | higher · plus haut | `< 1` → dividend not covered |
| `cash_conversion_cycle` | DIO + DSO − DPO (days) | ~unbounded | lower · plus bas | — |
| `dividend_payout_ratio` | dividends / earnings | ≥ 0 | context | — |
| `rule_of_40` | revenue growth + FCF margin | ~unbounded | higher · plus haut | `>= 0.4` → passes the rule |
| `sloan_accruals` | (NI − OCF) / avg assets | ~unbounded | lower · plus bas | — |
| `peg_ratio` | P/E ÷ 3y net-income CAGR (%) | > 0 | lower · plus bas | `<= 1` → growth at a reasonable price |
| `shareholder_yield` | (dividends + net buybacks) / mkt cap | ~unbounded | higher · plus haut | — |
| `mohanram_g` | Mohanram G (partial 6/8) | 0–6 | higher · plus haut | — (partial score, no published cutoff) |
| `dechow_f` | Dechow F (Model 1) | ≥ 0 | lower · plus bas | `>= 1` above-normal · `>= 1.85` substantial |
| `return_12_1` | 12-month return, last month skipped | ~unbounded | higher · plus haut | — |
| `high_52w_proximity` | close / 52-week high | 0–1 | higher · plus haut | — |
| `volatility_1y` | annualized σ of daily log returns | ≥ 0 | context | — |
| `ttm_*` / `price_to_earnings_ttm` / `price_to_sales_ttm` / `ttm_fcf_yield` | trailing 12 months | — | — | crawled + audited discrete-quarter issuers |
| `revenue_cagr_3y` / `net_income_cagr_3y` | 3-year compound growth | ~unbounded | higher · plus haut | — |
| `roic` | NOPAT / average invested capital | ~unbounded | higher · plus haut | — (`>= 0.15` in Quality compounders) |
| `gross_profitability` | gross profit / total assets | ~0–1 | higher · plus haut | — |
| `net_share_issuance` | YoY change of the period-end share count | ~unbounded | lower · plus bas | `> 0` → dilution |
| `positive_fcf_years_5y` | positive-FCF years among the last 5 | 0–5 | higher · plus haut | — |
| `altman_z_double_prime` | Altman Z″ (non-manufacturers, book equity) | ~unbounded | higher · plus haut | `> 2.6` safe · `< 1.1` distress |
| `croic` | FCF / average invested capital | ~unbounded | higher · plus haut | — (`>= 0.15` in Cash compounders) |
| `net_operating_assets` | (debt + equity − cash) / prior-year total assets | ~unbounded | lower · plus bas | — (`>= 1.2` in Bloated balance sheet) |
| `cash_runway_years` | cash / annual cash burn (burners only) | ≥ 0 | higher · plus haut | `< 1` → under a year of cash |
| `sustainable_growth_rate` | (net income − dividends) / opening equity | ~unbounded | higher · plus haut | — |
| `gross_margin_stability` | mean / σ of gross margin (up to 8 years) | > 0 | higher · plus haut | — (`>= 10` in Cash compounders) |
| `net_cash_to_market_cap` | (cash − debt) / market cap | ≤ 5 | higher · plus haut | `< 0` → net debt |
| `ev_to_fcf` | enterprise value / free cash flow | > 1 | lower · plus bas | — (`<= 12` in Net cash value) |

Direction reminder: distress and manipulation scores are **risk** measures (lower is
safer); value and quality metrics are **opportunity** measures (higher is better).
A margin, a multiple or a rate is **empty when what it divides by is zero or less** (a
negative revenue, an EBITDA or a pretax loss): its sign would mean the opposite.
Rappel : les scores de détresse/manipulation mesurent un **risque** (plus bas = plus sûr) ;
les métriques value/qualité mesurent une **opportunité** (plus haut = meilleur). Une marge, un
multiple ou un taux est **vide quand son diviseur est nul ou négatif** : son signe dirait le contraire.

---

## 1. Zmijewski score — `zmijewski_score`

**Formula**

```
X = −4.336 − 4.513·(net_income / total_assets)
            + 5.679·(total_liabilities / total_assets)
            + 0.004·(current_assets / current_liabilities)
probability of distress = 1 / (1 + e^(−X))
```

**EN** — A probit bankruptcy model (Zmijewski, 1984) that blends three signals:
profitability (ROA), leverage, and liquidity. The score is the model's linear predictor;
running it through the logistic function gives a probability of financial distress. `X > 0`
means the model assigns > 50 % probability of distress — the higher, the riskier. It is the
simplest of the three distress models (three ratios, no prior year needed), so it is the one
most often available.

**FR** — Modèle probit de faillite (Zmijewski, 1984) qui combine trois signaux : rentabilité
(ROA), levier et liquidité. Le score est le prédicteur linéaire du modèle ; passé dans la
fonction logistique il donne une probabilité de détresse financière. `X > 0` signifie que le
modèle estime > 50 % de probabilité de détresse — plus c'est haut, plus c'est risqué. C'est le
plus simple des trois modèles de détresse (trois ratios, sans année précédente), donc le plus
souvent disponible.

> **Caveat · Nuance** — The liquidity coefficient (`+0.004`) is tiny and positive, which is
> counter-intuitive (more liquidity nudges the score *up*); this is faithful to the published
> model and kept as-is. · Le coefficient de liquidité (`+0.004`) est minuscule et positif, ce
> qui est contre-intuitif ; c'est fidèle au modèle publié et conservé tel quel.

---

## 2. Ohlson O-Score — `ohlson_o`

**Formula**

```
O = −1.32 − 0.407·log(total_assets / 1,000,000)        (assets in millions, Ohlson's units)
        + 6.03·(total_liabilities / total_assets)
        − 1.43·(working_capital / total_assets)
        + 0.0757·(current_liabilities / current_assets)
        − 1.72·OENEG − 2.37·(net_income / total_assets)
        − 1.83·(operating_cashflow / total_liabilities)
        + 0.285·INTWO − 0.521·CHIN

OENEG = 1 if total_liabilities > total_assets else 0        (negative equity)
INTWO = 1 if net_income < 0 in both this year AND last year else 0
CHIN  = (NIₜ − NIₜ₋₁) / (|NIₜ| + |NIₜ₋₁|)                    (scaled change in earnings)
probability of distress = 1 / (1 + e^(−O))
```

**EN** — A 9-variable logistic bankruptcy model (Ohlson, 1980), generally regarded as more
accurate than Altman's Z on modern data. It adds size, negative-equity and earnings-trajectory
signals on top of leverage and liquidity. `O > 0` corresponds to > 50 % modelled probability
of distress. Because `CHIN` and `INTWO` compare two consecutive years, **the earliest period
of a company is always `NaN`**.

**FR** — Modèle logistique de faillite à 9 variables (Ohlson, 1980), généralement jugé plus
précis que le Z d'Altman sur données récentes. Il ajoute la taille, les capitaux propres
négatifs et la trajectoire des résultats, en plus du levier et de la liquidité. `O > 0`
correspond à > 50 % de probabilité modélisée de détresse. Comme `CHIN` et `INTWO` comparent
deux années consécutives, **la première période d'une société est toujours `NaN`**.

> **Caveats · Nuances** — Two documented deviations from the 1980 paper, because crible is
> multi-currency and provider-agnostic (Ohlson fitted a US-firm sample): the size term takes
> total assets in millions of the reporting currency (Ohlson's Compustat units) instead of
> dividing them by a US GNP price-level index; and "funds from operations" is proxied by
> `operating_cashflow` (alternative: `net_income + depreciation_and_amortization`). Until
> engine schema 13 the size term read raw units, which lowered every O by about 5.6 and let
> `O < 0` pass almost every company. A filer in a currency far from the dollar's scale (JPY,
> IDR) still carries it: `0.407·ln(150)` ≈ 2 points for yen. The practical cutoff is often
> stated as probability > 0.5 (`O > 0`); Ohlson's own misclassification-minimising cutoff
> was ≈ 0.038.
> · Deux écarts documentés au papier de 1980, crible étant multi-devises et agnostique du
> fournisseur : le terme de taille prend l'actif en millions de la devise de publication (les
> unités Compustat d'Ohlson) au lieu de le diviser par un indice de prix PNB américain ; et
> les « funds from operations » sont approximés par `operating_cashflow`. Jusqu'au schéma 13,
> le terme lisait des unités brutes, ce qui abaissait chaque O d'environ 5,6 et laissait
> passer presque toutes les sociétés sous `O < 0`. Une devise d'échelle éloignée du dollar
> (JPY, IDR) garde son biais : ≈ 2 points pour le yen. Le seuil pratique est souvent une
> probabilité > 0,5 (`O > 0`).

---

## 3. Montier C-Score — `montier_c` (+ 6 flags)

**Formula** — sum of six red flags (each 0 or 1); `montier_c` ∈ {0…6}. A raised flag is **bad**.

| Flag column | Raised (=1) when… |
|---|---|
| `montier_ni_cfo_diverging` | `net_income − operating_cashflow` grows vs last year (earnings outrun cash) |
| `montier_dso_rising` | days sales outstanding `accounts_receivable/revenue` rises |
| `montier_dsi_rising` | days sales of inventory `inventory/cost_of_goods_sold` rises |
| `montier_oca_to_rev_rising` | other current assets / revenue rises |
| `montier_depr_declining` | depreciation rate `D&A/gross_ppe` falls (lives extended to lift earnings) |
| `montier_asset_growth_high` | total assets grow `> 10 %` (aggressive/acquisitive) |

**EN** — James Montier's "Cooking the Books" checklist (2008): six accounting red flags that,
together, flag likely earnings manipulation — a companion to Beneish's M-Score with a simpler,
binary reading. 0–1 is clean, 5–6 is an aggressive-accounting candidate. Each flag compares the
current year with the prior one, so **the first period is `NaN`**, and a flag whose inputs are
missing nulls the whole score (never imputed).

**FR** — La checklist « Cooking the Books » de James Montier (2008) : six drapeaux comptables
qui, ensemble, signalent une probable manipulation des résultats — complément du M-Score de
Beneish avec une lecture binaire plus simple. 0–1 est propre, 5–6 est un candidat à la
comptabilité agressive. Chaque drapeau compare l'année courante à la précédente, donc **la
première période est `NaN`**, et un drapeau dont les entrées manquent annule tout le score.

> **Caveats · Nuances** — crible has only a combined `depreciation_and_amortization` (not
> depreciation alone), so the depreciation-rate flag uses `D&A/gross_ppe` as a proxy; "other
> current assets" is proxied by `current_assets − cash − receivables − inventory`.
> · crible n'a qu'un `depreciation_and_amortization` combiné, donc le drapeau de dépréciation
> utilise `D&A/gross_ppe` comme proxy ; les « autres actifs courants » sont approximés.

---

## 4. Greenblatt magic formula — `magic_formula_rank`, `greenblatt_earnings_yield`, `greenblatt_roc`

**Formula**

```
greenblatt_earnings_yield = EBIT / enterprise_value          (cheapness)
greenblatt_roc            = EBIT / (working_capital + net_ppe)  (capital efficiency)
magic_formula_rank        = mean( percentile(earnings_yield ↑), percentile(roc ↑) )   → 0–100
```

**EN** — Joel Greenblatt's *Magic Formula* (2005) ranks companies by two factors at once:
how cheap they are (earnings yield, EBIT/EV) and how good the business is (return on capital,
EBIT over tangible capital employed). crible publishes each factor plus a combined 0–100
`magic_formula_rank`, computed within the company's peer group (region×sector when it holds
≥ 5 companies, otherwise the whole snapshot). Higher is better; `>= 80` is the top quintile.

**FR** — La *Magic Formula* de Joel Greenblatt (2005) classe les sociétés sur deux facteurs à
la fois : leur bon marché (earnings yield, EBIT/EV) et la qualité du business (return on
capital, EBIT sur le capital tangible employé). crible publie chaque facteur plus un
`magic_formula_rank` combiné 0–100, calculé au sein du groupe de pairs (région×secteur si ≥ 5
sociétés, sinon tout le snapshot). Plus haut = meilleur ; `>= 80` est le quintile de tête.

> **Caveats · Nuances** — Greenblatt ranks by ordinal position and sums the two ranks; crible
> uses a percentile-mean (equivalent ordering, native to its rank system). When invested capital
> (`working_capital + net_ppe`) or enterprise value is **non-positive**, the ratio would sign-flip
> and is left **undefined (NaN)** — the company is simply excluded from `magic_formula_rank`, never
> imputed. Greenblatt also excludes financials and utilities, which crible does **not**. The rank is
> kept **separate** from `composite_rank`. · Greenblatt classe par rang ordinal et somme les deux
> rangs ; crible utilise une moyenne de percentiles (ordre équivalent). Quand le capital investi
> (`working_capital + net_ppe`) ou l'enterprise value est **non positif**, le ratio s'inverserait :
> il est laissé **indéfini (NaN)** — la société est exclue de `magic_formula_rank`, jamais imputée.
> Greenblatt exclut aussi la finance et les utilities, ce que crible ne fait **pas**. Rang **séparé**
> de `composite_rank`.

---

## 5. Graham number — `graham_number`, `graham_margin_of_safety`

**Formula**

```
EPS  = common_earnings / shares_outstanding       (weighted average; common_earnings: §21)
BVPS = total_equity / shares_outstanding_end      (period-end count, average as fallback)
graham_number = √( 22.5 · EPS · BVPS )        only when EPS > 0 AND BVPS > 0, else NaN
graham_margin_of_safety = graham_number / price − 1
```

**EN** — Benjamin Graham's back-of-envelope fair value for a defensive investor. The `22.5`
is `15 × 1.5` — his ceilings of 15× earnings and 1.5× book value. `graham_margin_of_safety`
compares it to the current price: `> 0` means the stock trades **below** its Graham number
(a margin of safety). It is only defined for profitable companies with positive book value.

**FR** — La juste valeur « au dos de l'enveloppe » de Benjamin Graham pour l'investisseur
défensif. Le `22.5` vaut `15 × 1,5` — ses plafonds de 15× les bénéfices et 1,5× la valeur
comptable. `graham_margin_of_safety` la compare au prix : `> 0` signifie que le titre se
traite **sous** son nombre de Graham (marge de sécurité). Défini seulement pour les sociétés
rentables à valeur comptable positive.

> **Caveat · Nuance** — Price applies to the **latest fiscal period only** (crible never
> back-dates prices), so `graham_margin_of_safety` is populated on the latest row alone.
> · Le prix ne s'applique qu'à la **dernière période fiscale** ; `graham_margin_of_safety`
> n'est renseigné que sur la ligne la plus récente.

---

## 6. NCAV / net-net — `ncav`, `ncav_to_market_cap`

**Formula**

```
ncav = current_assets − total_liabilities            (Graham's net current asset value)
ncav_to_market_cap = ncav / market_cap
```

**EN** — Graham's deepest value screen: net current asset value is what's left for shareholders
if you liquidate current assets and pay off **all** liabilities. A "net-net" is a stock trading
below two-thirds of its NCAV per share — i.e. `ncav_to_market_cap >= 1.5` (market cap ≤ ⅔·NCAV).
Rare, often tiny or distressed companies, but historically a strong deep-value cohort.

**FR** — Le screen value le plus profond de Graham : la valeur nette des actifs courants est ce
qui reste aux actionnaires si l'on liquide les actifs courants et rembourse **tout** le passif.
Un « net-net » est un titre qui se traite sous les deux tiers de sa NCAV par action — soit
`ncav_to_market_cap >= 1.5` (capitalisation ≤ ⅔·NCAV). Rare, souvent petites sociétés ou en
difficulté, mais historiquement une cohorte deep-value performante.

> **Caveat · Nuance** — This is the strict form (current assets − total liabilities); crible
> does not track preferred stock separately to subtract it. `ncav_to_market_cap` needs a price,
> so it is latest-period only. · Forme stricte (actifs courants − passif total) ; crible ne suit
> pas les actions de préférence séparément. `ncav_to_market_cap` exige un prix (dernière période).

---

## 7. EBITDA & margin — `ebitda`, `ebitda_margin`

**Formula**

```
ebitda        = provider-reported EBITDA when available, else earnings_before_interest_and_taxes + depreciation_and_amortization
ebitda_margin = ebitda / revenue
```

**EN** — Earnings before interest, taxes, depreciation and amortization — a rough proxy for
operating cash generation before capital structure and accounting depreciation. crible prefers
the provider's reported EBITDA when present (higher fidelity) and otherwise derives it as
`EBIT + D&A`. `ebitda_margin` is the share of revenue that reaches EBITDA.

**FR** — Bénéfice avant intérêts, impôts, dépréciations et amortissements — un proxy grossier
de la génération de cash opérationnel avant structure de capital et amortissements comptables.
crible préfère l'EBITDA reporté par le fournisseur quand il existe (meilleure fidélité) et le
dérive sinon en `EBIT + D&A`. `ebitda_margin` est la part du chiffre d'affaires qui atteint
l'EBITDA.

> **Note** — `ev_to_ebitda_ratio` and `net_debt_to_ebitda_ratio` divide by this `ebitda`, the
> one of the row, and are empty when it is zero or less. · `ev_to_ebitda_ratio` et
> `net_debt_to_ebitda_ratio` divisent par cet `ebitda`, celui de la ligne, et sont vides
> quand il est nul ou négatif.

---

## 8. Free-cash-flow quality — `fcf_margin`, `fcf_conversion`

**Formula**

```
fcf_margin     = free_cash_flow / revenue
fcf_conversion = free_cash_flow / net_income
```

**EN** — How much cash the business actually keeps. `fcf_margin` is free cash flow as a share
of revenue; `fcf_conversion` is how much of reported earnings turns into free cash — above 1
means the company converts **more** than 100 % of its accounting profit into cash (a quality
sign); persistently below 1 hints earnings aren't backed by cash.

**FR** — Combien de cash le business garde réellement. `fcf_margin` est le free cash flow
rapporté au chiffre d'affaires ; `fcf_conversion` mesure combien des résultats comptables se
transforment en cash libre — au-dessus de 1, la société convertit **plus** de 100 % de son
profit comptable en cash (signe de qualité) ; durablement sous 1, les résultats ne sont pas
adossés à du cash.

> **Caveat · Nuance** — `fcf_conversion` is empty on a loss and noisy when `net_income` is near
> zero; read it alongside the level of earnings. · `fcf_conversion` est vide en cas de perte et
> bruité quand `net_income` est proche de zéro ; à lire avec le niveau de résultat.

---

## 9. Dividend coverage — `dividend_coverage`

**Formula**

```
dividend_coverage = net_income / |dividends_paid|        (NaN when no dividend is paid)
                    both of the common stock alone when the source tells them apart (§21)
```

**EN** — How many times net income covers the dividend. `> 1` means earnings comfortably fund
the payout; `< 1` means the company pays out more than it earns (funded from reserves or debt —
a sustainability risk). Non-payers are `NaN`, not zero.

**FR** — Combien de fois le résultat net couvre le dividende. `> 1` signifie que les bénéfices
financent confortablement le versement ; `< 1` signifie que la société distribue plus qu'elle ne
gagne (puisé dans les réserves ou la dette — risque de soutenabilité). Les non-payeurs sont
`NaN`, pas zéro.

> **Caveat · Nuance** — Coverage is measured on net income, not free cash flow; a cash-based
> payout ratio would use `free_cash_flow`. · La couverture est mesurée sur le résultat net, pas
> le free cash flow ; un ratio basé cash utiliserait `free_cash_flow`.

---

## 10. Cash conversion cycle — `cash_conversion_cycle` (+ `operating_cycle`)

**Formula**

```
DIO = 365 · average_inventory / cost_of_goods_sold
DSO = 365 · average_accounts_receivable / revenue
DPO = 365 · average_accounts_payable / cost_of_goods_sold
cash_conversion_cycle = DIO + DSO − DPO          operating_cycle = DIO + DSO
receivables_turnover = revenue / average_accounts_receivable = 365 / DSO
```

**EN** — How many days cash is trapped in the working-capital loop: inventory sits, customers
pay late, suppliers get paid. Lower is better; a NEGATIVE cycle (retailers, marketplaces) means
suppliers finance the operations. Computed from the same published `days_of_*` components, so
the composite can never diverge from its displayed inputs.

**FR** — Combien de jours le cash reste piégé dans le cycle d'exploitation : les stocks dorment,
les clients paient tard, les fournisseurs sont réglés. Plus bas = mieux ; un cycle NÉGATIF
(distribution, places de marché) signifie que les fournisseurs financent l'exploitation. Calculé
depuis les mêmes composantes `days_of_*` publiées — le composite ne peut pas diverger de ses
entrées affichées.

> **Caveat · Nuance** — Averages need a prior year: the first period is `NaN`. Compare within a
> sector — cycles are structural. · Les moyennes exigent l'exercice précédent : la première
> période est `NaN`. À comparer au sein d'un secteur — les cycles sont structurels.

---

## 11. Dividend payout — `dividend_payout_ratio`

**Formula**

```
dividend_payout_ratio = |dividends_paid| / net_income
                        both of the common stock alone when the source tells them apart (§21)
```

**EN** — The payout ratio is the inverse view of `dividend_coverage` (a payout of 0.5 = coverage
of 2): what share of earnings is distributed. The former `return_on_invested_capital` column is
**no longer published** (engine schema 9): financetoolkit's formula, (NI − dividends) /
(equity + debt), is not a return on invested capital, and a wrong ROIC is worse than none.
`greenblatt_roc` (EBIT / invested capital) is the return-on-capital measure to screen on.

**FR** — Le payout est la vue inverse de `dividend_coverage` (payout 0,5 = couverture 2) : la
part du résultat distribuée. L'ancienne colonne `return_on_invested_capital` **n'est plus
publiée** (schéma moteur 9) : la formule de financetoolkit, (RN − dividendes) / (capitaux
propres + dette), n'est pas un ROIC, et un faux ROIC est pire que pas de ROIC. Pour filtrer sur
la rentabilité du capital, utiliser `greenblatt_roc` (EBIT / capital investi).

---

## 12. Rule of 40 — `rule_of_40`

**Formula**

```
rule_of_40 = revenue_growth (YoY) + fcf_margin
```

**EN** — The SaaS heuristic (Feld, 2015) generalized: growth and profitability are exchangeable,
their sum should exceed 40 % (`>= 0.4`). A company growing 50 % may burn 10 % of revenue; a
mature one growing 5 % should convert 35 %+ into free cash flow. Here it uses the FCF-margin
variant — the strictest, cash-based one.

**FR** — L'heuristique SaaS (Feld, 2015) généralisée : croissance et rentabilité s'échangent,
leur somme doit dépasser 40 % (`>= 0.4`). Une société qui croît de 50 % peut brûler 10 % du
chiffre d'affaires ; une société mature à 5 % de croissance doit en convertir 35 %+ en free cash
flow. Variante FCF-margin — la plus stricte, basée cash.

> **Caveat · Nuance** — Designed for software/recurring-revenue models; read it as noise for
> banks, insurers and cyclicals. · Conçue pour les modèles logiciels/récurrents ; à considérer
> comme du bruit pour banques, assureurs et cycliques.

---

## 13. Sloan accruals — `sloan_accruals`

**Formula**

```
sloan_accruals = (net_income − operating_cashflow) / average_total_assets
```

**EN** — The accrual anomaly (Sloan, 1996): earnings not backed by operating cash are the
least persistent part of profit, and high-accrual firms historically underperform. Lower —
ideally negative — is better. Deliberately deflated by AVERAGE total assets per the paper,
unlike `beneish_tata` which uses ending assets (both are published; they answer at different
granularities).

**FR** — L'anomalie des accruals (Sloan, 1996) : les bénéfices non adossés au cash
d'exploitation sont la part la moins persistante du profit, et les sociétés à accruals élevés
sous-performent historiquement. Plus bas — idéalement négatif — c'est mieux. Déflaté par le
total d'actifs MOYEN conformément au papier, contrairement à `beneish_tata` qui utilise l'actif
de clôture (les deux sont publiés ; ils répondent à des granularités différentes).

---

## 14. PEG ratio — `peg_ratio`

**Formula**

```
peg_ratio = (price / EPS) / (3-year net-income CAGR × 100)        (EPS: §5)
            defined only when EPS > 0, net_income > 0 at both endpoints and the CAGR > 0
```

**EN** — Lynch's growth-at-a-reasonable-price yardstick: a P/E is cheap or dear relative to the
growth backing it. `<= 1` is the classic GARP threshold. crible uses the 3-year earnings CAGR
(needs 4 annual periods — EDGAR's 8-year depth qualifies) rather than one noisy YoY print.

**FR** — L'étalon « croissance à prix raisonnable » de Lynch : un P/E n'est cher ou bon marché
que relativement à la croissance qui le soutient. `<= 1` est le seuil GARP classique. crible
utilise le CAGR des bénéfices sur 3 ans (4 exercices requis — la profondeur EDGAR de 8 ans
suffit) plutôt qu'une variation annuelle bruitée.

> **Caveat · Nuance** — Price applies to the latest fiscal period only (like Altman x4): older
> periods are `NaN`. Negative or shrinking earnings → no PEG, never a sign-flipped one. · Le
> prix ne s'applique qu'au dernier exercice (comme Altman x4). Bénéfices négatifs ou en
> décroissance → pas de PEG, jamais un ratio au signe inversé.

---

## 15. Shareholder yield — `shareholder_yield`

**Formula**

```
buyback_value = (shares_prior − shares) × price
shareholder_yield = (|dividends_paid| + buyback_value) / market_cap
```

**EN** — Total cash returned to shareholders: dividends plus net buybacks, as a yield on market
cap. Buybacks are proxied by the share-count decline valued at the current price — issuance
reads NEGATIVE, so serial diluters show a drag, not a bonus. `common_stock_issuance` (34.6 %
populated) is deliberately not used; the share count (83 %) is the more reliable signal. `NaN`
when the count halves or doubles in a year (a split, a merger or a unit change between
filings — the bound `net_share_issuance` applies): that is no capital return.

**FR** — Le cash total rendu aux actionnaires : dividendes plus rachats nets, en rendement sur
la capitalisation. Les rachats sont approximés par la baisse du nombre d'actions valorisée au
prix courant — une émission compte NÉGATIVEMENT, donc les dilueurs en série affichent un frein,
pas un bonus. `common_stock_issuance` (34,6 % renseigné) est volontairement écarté ; le nombre
d'actions (83 %) est le signal le plus fiable. `NaN` quand le nombre d'actions est divisé ou
multiplié par deux ou plus en un an (split, fusion ou changement d'unité entre deux dépôts —
la borne de `net_share_issuance`) : ce n'est pas un retour de capital.

---

## 16. Price momentum — `return_6m`, `return_12_1`, `high_52w_proximity`, `volatility_1y`

**Formula**

```
return_6m          = close / close(asof − 182d) − 1
return_12_1        = close(asof − 30d) / close(asof − 365d) − 1
high_52w_proximity = close / max(close over 365d)
volatility_1y      = std(daily log returns over 365d) × √252
```

**EN** — Cross-sectional price factors, latest fiscal row only (prices are never back-dated).
`return_12_1` is the academic classic (Jegadeesh & Titman, 1993): the last month is skipped
because it mean-reverts. `high_52w_proximity` at 1.0 means the stock sits at its 52-week high —
a documented momentum signal in its own right. The ONE implementation lives in
`compute/momentum.py`; the crawl path, the dump distillates and `momentum_rank`'s input all
call it (a parity test locks the three paths together). **`momentum_rank` deliberately stays on
`return_6m` this release**: switching its input to 12-1 would NULL the rank for every symbol
with 6–12.5 months of price history while coverage is scaling 10×, and would churn
`composite_rank` at the same time as the default sort. The pillar swap is a separate, explicit
decision once 12-1 coverage catches up.
A daily quote brings no momentum: the features stay those of the crawled bars, as of the last
one, for up to 120 days (the crawl passes four times a year), then they are empty.

**FR** — Facteurs de prix cross-sectionnels, dernière ligne fiscale uniquement (les prix ne
sont jamais rétro-datés). `return_12_1` est le classique académique (Jegadeesh & Titman, 1993) :
le dernier mois est exclu car il tend à revenir à la moyenne. `high_52w_proximity` à 1,0
signifie que le titre est à son plus-haut sur 52 semaines — un signal de momentum documenté en
soi. L'implémentation UNIQUE vit dans `compute/momentum.py` ; le chemin crawl, les distillats
de dumps et l'entrée de `momentum_rank` l'appellent tous (un test de parité verrouille les
trois chemins). **`momentum_rank` reste volontairement sur `return_6m` cette version** : basculer
sur le 12-1 annulerait le rank pour tout titre ayant 6 à 12,5 mois d'historique en pleine
multiplication par 10 de la couverture, et ferait churner `composite_rank` en même temps que le
tri par défaut. La bascule est une décision séparée et explicite quand la couverture du 12-1
aura rejoint celle du 6 mois.

> **Caveat · Nuance** — All four need real history (the published window is 400 days); a base
> the history does not reach is `NaN`, never extrapolated. Volatility uses the same full-year
> reach rule — a short window would understate risk. · Les quatre exigent un historique réel
> (la fenêtre publiée est de 400 jours) ; une base hors d'atteinte est `NaN`, jamais extrapolée.
> La volatilité suit la même règle d'année pleine — une fenêtre courte sous-estimerait le risque.

---

## 17. Mohanram G-Score — `mohanram_g` (+ 6 signals) — **partial: 6 of 8**

**Formula**

```
g1 = ROA (NI / avg TA)                > peer median          g4 = var(ROA)          < peer median
g2 = CFO-ROA (OCF / avg TA)           > peer median          g5 = var(rev growth)   < peer median
g3 = OCF > NI (per-symbol)                                   g6 = capex / beginning TA > peer median
mohanram_g = Σ signals (0–6) — one undecidable signal nulls the score
```

**EN** — Mohanram (2005, *Separating Winners from Losers among Low Book-to-Market Stocks*)
scores GROWTH stocks on fundamentals the way Piotroski scores value stocks: profitability and
cash generation above the peer median, earnings and growth stability, and investment intensity
(for growth firms, spending MORE than peers is the good sign — the inverse of a value screen).
Peer group = region×sector (min 5 peers, else global) — the same machinery as the FR-015 ranks.
**Two of the paper's eight signals are missing**: R&D intensity and advertising intensity have
no canonical field (no keyless provider maps them). The score is explicitly 0–6, labeled
"partial", and carries **no color verdict** — the published 6-of-8 cutoff does not transfer.

**FR** — Mohanram (2005) note les valeurs de CROISSANCE sur les fondamentaux comme Piotroski
note les valeurs décotées : rentabilité et génération de cash au-dessus de la médiane des pairs,
stabilité des bénéfices et de la croissance, et intensité d'investissement (pour une valeur de
croissance, investir PLUS que ses pairs est le bon signe — l'inverse d'un filtre value). Groupe
de pairs = région×secteur (5 pairs minimum, sinon global) — la même mécanique que les ranks
FR-015. **Deux des huit signaux du papier manquent** : les intensités R&D et publicité n'ont pas
de champ canonique (aucun fournisseur keyless ne les publie). Le score est explicitement 0–6,
étiqueté « partiel », et ne porte **aucun verdict couleur** — le seuil publié 6-sur-8 ne
transfère pas.

> **Caveat · Nuance** — Designed for low book-to-market stocks; on deep-value names read
> Piotroski instead. Variability signals need ≥3 usable periods. · Conçu pour les faibles
> book-to-market ; sur la deep value, lire Piotroski. Les signaux de variabilité exigent ≥3
> périodes utilisables.

---

## 18. Dechow F-Score — `dechow_f` (+ 7 components) — **Model 1, accounting core**

**Formula**

```
logit = −7.893 + 0.790·rsst + 2.518·ch_rec + 1.191·ch_inv
        + 1.979·soft_assets + 0.171·ch_cs − 0.932·ch_roa + 1.029·issue
F = sigmoid(logit) / 0.0037          (0.0037 = the sample's misstatement base rate)
```

**EN** — Dechow, Ge, Larson & Sloan (2011, *Predicting Material Accounting Misstatements*)
trained this logistic model on SEC AAER enforcement cases. F is the modelled misstatement
probability relative to the unconditional base rate: **F ≥ 1 above-normal risk, ≥ 1.85
substantial, ≥ 2.45 high** (published cutoffs). It completes the forensic family: Beneish
(manipulation profile), Montier (red-flag count), Dechow (calibrated probability). crible ships
**Model 1 only** — the financial-statement variant; Models 2–3 add off-balance-sheet and
market variables (abnormal returns) that keyless data does not carry. Documented proxies:
RSST = ΔWC + ΔNCO + ΔFIN telescopes to Δ(total_assets − total_liabilities − cash) / average
total assets, which is what crible computes — the debt split and marketable securities cancel
out, so their absence no longer nulls F. The issuance dummy reads a parsed cash-flow statement
without a `common_stock_issuance` line as no issuance (no statement at all stays `NaN`; 34.6 %
populated; Dechow's variable also counts debt issuance).

**FR** — Dechow, Ge, Larson & Sloan (2011) ont entraîné ce modèle logistique sur les dossiers
d'exécution AAER de la SEC. F est la probabilité modélisée de manipulation rapportée au taux de
base : **F ≥ 1 risque au-dessus de la normale, ≥ 1,85 substantiel, ≥ 2,45 élevé** (seuils
publiés). Il complète la famille forensique : Beneish (profil de manipulation), Montier
(compteur de drapeaux), Dechow (probabilité calibrée). crible ne publie que le **Model 1** — la
variante purement comptable ; les Models 2–3 ajoutent du hors-bilan et des variables de marché
absentes des données keyless. Écarts documentés : la composante FIN du RSST n'a ni
investissements long terme ni actions de préférence (non canoniques). RSST = ΔWC + ΔNCO + ΔFIN
se télescope en Δ(actif total − passif total − trésorerie) / actif moyen, ce que calcule crible :
la ventilation de la dette et les titres de placement s'annulent, leur absence n'annule plus F.
Le dummy d'émission lit un tableau de flux parsé sans ligne `common_stock_issuance` comme une
absence d'émission (sans tableau du tout : `NaN` ; 34,6 % renseigné ; la variable de Dechow
compte aussi les émissions de dette).

> **Caveat · Nuance** — `ch_cs` needs two consecutive cash-sales figures, so a company's first
> TWO periods never carry an F. · `ch_cs` exige deux chiffres consécutifs de ventes cash : les
> deux premières périodes d'une société ne portent jamais de F.

---

## 19. Trailing twelve months — `ttm_revenue`, `ttm_net_income`, `ttm_operating_cashflow`, `ttm_free_cash_flow`, `price_to_earnings_ttm`, `price_to_sales_ttm`, `ttm_fcf_yield`

**Formula**

```
ttm_<flow> = Σ last 4 quarterly figures      (period-ends must span 240–300 days)
price_to_earnings_ttm = market_cap / ttm_net_income      (NaN when NI ≤ 0)
                        over the four quarters' common_earnings when they are known (§21)
price_to_sales_ttm    = market_cap / ttm_revenue
ttm_fcf_yield         = ttm_free_cash_flow / market_cap
```

**EN** — Annual figures can be up to a year stale; the TTM sums the last four reported
quarters, so a P/E (TTM) reflects the most recent twelve months actually filed. Landed as
COLUMNS on the latest row — never extra rows, so one-row-per-symbol semantics hold everywhere.
Guard: the four quarter-ends must span roughly a year (240–300 days) — gapped, duplicated or
semi-annual reporters get NaN instead of a wrong sum. Balance-sheet items are point-in-time and
deliberately excluded. **Reach (v2): audited US issuers reporting DISCRETE quarters (EDGAR
10-Qs, 70–100-day durations — preferred over the scraped quarterlies, never source-mixed) plus
the crawled (yfinance) tier.** Issuers filing only year-to-date cash-flow durations honestly
stay without a TTM — YTD figures are never differenced into quarters.

**FR** — Les chiffres annuels peuvent dater d'un an ; le TTM somme les quatre derniers
trimestres publiés, donc un P/E (TTM) reflète les douze derniers mois réellement déposés. Posé
en COLONNES sur la dernière ligne — jamais en lignes supplémentaires, la sémantique
une-ligne-par-société tient partout. Garde-fou : les quatre fins de trimestre doivent couvrir
environ un an (240–300 jours) — trous, doublons ou reporting semestriel donnent NaN plutôt
qu'une somme fausse. Les postes de bilan sont des instantanés, exclus à dessein. **Portée
(v2) : les émetteurs US audités publiant des trimestres DISCRETS (10-Q EDGAR, durées de 70 à
100 jours — préférés aux trimestriels scrapés, jamais mélangés) plus le tier crawlé
(yfinance).** Un émetteur ne publiant que du cumul annuel (YTD) reste honnêtement sans TTM —
un cumul n'est jamais différencié en trimestres.

> **Caveat · Nuance** — Provider restatements can make a TTM sum drift from the annual figure;
> the two are never reconciled — both are shown. · Les retraitements peuvent faire diverger la
> somme TTM du chiffre annuel ; jamais réconciliés — les deux sont affichés.

---

## 20. 3-year CAGR — `revenue_cagr_3y`, `net_income_cagr_3y`

**Formula**

```
cagr_3y = (x_t / x_{t−3})^(1/3) − 1        defined only when both endpoints > 0
```

**EN** — The 3-year compound trajectory as first-class, filterable columns (needs 4 annual
periods — EDGAR's 8-year depth qualifies broadly). One YoY print is noisy; the 3-year CAGR is
the smoothed view. **`peg_ratio` divides P/E by exactly `net_income_cagr_3y`** — one shared
definition, never two. Negative or zero endpoints → `NaN` (a fractional power of a negative is
undefined, and a sign-flipped growth rate would be worse than a missing one).

**FR** — La trajectoire composée sur 3 ans en colonnes filtrables de premier rang (4 exercices
requis — la profondeur EDGAR de 8 ans suffit largement). Une variation annuelle est bruitée ;
le CAGR 3 ans est la vue lissée. **`peg_ratio` divise le P/E par exactement
`net_income_cagr_3y`** — une seule définition partagée, jamais deux. Extrémités négatives ou
nulles → `NaN` (puissance fractionnaire d'un négatif indéfinie, et un taux au signe inversé
serait pire qu'un taux manquant).

---

## 21. Engine conventions (schema 10) · Conventions du moteur (schéma 10)

**EN** — Rules every column above follows since engine schema 9, completed in 10 (a full
recompute ships them):

- **Prior year means a fiscal year back.** Every year-over-year growth (`*_growth`), delta
  (Piotroski, Beneish, Montier, Dechow, Ohlson, Mohanram) and opening/closing average compares
  with the period ending **300–430 days** earlier (a bare-year label like `2024` reads as
  2024-12-31). Across a gap — FSDS history ending in 2018 next to a crawl starting in 2021 — the
  comparison is `NaN`, never a three-year jump presented as one year. The 3-year CAGR needs a
  base ending 900–1290 days earlier.
- **Growth needs a positive base.** `*_growth = (x − prior) / prior`, `NaN` when the prior is
  ≤ 0: −10 → +5 is not a « −150 % » decline. Outflows reported negative (capex, dividends) grow
  by their magnitude.
- **No multiple over a non-positive denominator.** P/E (EPS ≤ 0), P/B, ROE, debt/equity and the
  equity multiplier (equity ≤ 0), price/cash-flow and EV/OCF (OCF ≤ 0), price/FCF (FCF ≤ 0),
  EV/EBIT and EV/EBITDA (≤ 0) are `NaN` — a loss-maker with negative equity no longer passes
  `classic-value` or `quality`. `earnings_yield` keeps its sign: a loss is a negative yield that
  ranks the company last on value. ±∞ never reaches the snapshot.
- **Piotroski F is in-house**: each of the nine criteria is `NULL` when an input or the prior
  year is missing (so the first period has no score), and `piotroski_f` is `NULL` unless all
  nine are decidable. Accruals test `operating_cashflow > net_income` on the same base.
- **Market cap uses the period-end share count** (`shares_outstanding_end`: `OrdinarySharesNumber`
  / EDGAR `CommonStockSharesOutstanding`, the weighted average as a per-period fallback — also
  when the two are more than 2× apart, i.e. in different share units, as Yahoo's BRK-B), and so
  do EV, P/B, Graham's BVPS, NCAV/market cap and the shareholder-yield buyback term. EPS stays on
  the weighted average.
- **Earnings of a share are those of the common stock** (`common_earnings`). What the preferred
  shares take, or the profit of another class, is not in the EPS, P/E, earnings yield, PEG,
  Graham number and P/E (TTM): Fannie Mae made 14.4 billion dollars in 2025, 9 million of them
  for its shareholders. The source's income of the common stock is used when the EPS it reports,
  times the share count here, comes within 5 % of it and closer to it than to `net_income`;
  otherwise the whole `net_income` is, as when the average counts the shares of every class
  (Bradesco). When the reported EPS makes neither, it is believed if something else says the
  same: it is within 25 % of the income of the common stock (Brookfield Infrastructure Partners:
  0.90 dollar a unit), it is the income over the shares of the year end, or the shares have had the
  same part of the profit for years (the certificates of a Norwegian savings bank). An EPS that is
  the source's own income over its own shares is of before a split or in another currency, and
  changes nothing. More than 25 % apart with none of these, nobody knows what a share earned: EPS,
  P/E, earnings yield, PEG and the Graham number are `NaN`. Payout, coverage and the dividend yields leave out the preferred's dividends on the
  same condition. The P/E (TTM) is `NaN` when the quarters do not say and the last year has more
  than 10 % going elsewhere. ROE, margins, scores and `net_income` itself are the company's. ·
  **Le bénéfice d'une action est celui des actions ordinaires** : ni la part des actions de
  préférence, ni celle d'une autre classe, quand le BPA publié par la source le confirme ; sinon
  `net_income` entier, ou `NaN` quand ce BPA dit tout autre chose et que rien ne l'explique. ROE, marges et scores restent ceux de la société.
- **The debt of a US filer is what it borrowed.** `total_debt` adds up the loans of its balance
  sheet, without its operating leases (Amazon: 69 billion dollars). Where only the crawl gives it, it is
  Yahoo's total, which has the leases in it (153 billion).
- **Quotes in minor units.** London, Johannesburg and Tel Aviv listings in GBP/ZAR/ILS are priced in
  pence/cents/agorot by every price source and converted accordingly; the crawl records the
  currency Yahoo actually quotes in, which wins over the listed one (CCEP.L is listed in EUR, the
  currency it reports in, and trades in pence).
- **Price in the statements' currency.** When a source records the reporting currency (ESEF
  `_currency`; the crawl's Yahoo `financialCurrency` — ArcelorMittal files in USD and quotes in
  EUR, BREN.JK files in USD and quotes in IDR) the price is converted before any multiple, with
  the ECB cross rate; a minor-unit quote (GBp/GBX pence, ZAc, ILA) is always taken to its major
  unit. No rate → the price-based columns are `NaN` (`reporting_currency` records the currency
  used). A listing whose own sources give no currency takes the one of another listing holding the
  same filing, figure for figure (Sandvik in Stuttgart: kronor, as in Stockholm). Without one, a
  listing quoted in another currency than its company's country gets no price-based column.
- **American shares in Santiago.** The exchange lists them twice, in dollars (`VZ`) and in pesos
  (`VZCL`), and Yahoo mixes the bars of both under the dollar line, `VZ.SN`. The share's own
  American price (same ISIN) tells them apart, a peso being a thousandth of a dollar: only the
  bars in dollars are read, by the snapshot and by the price chart. No American price → no bar.
- **Receipts of a fraction of a share carry no price-based column.** A Brazilian (`COWC34.SA`) or
  Canadian (`COST.TO`, « CDR ») receipt is a fraction of the foreign share in a ratio no source
  gives, while the share count is the company's: use the company's own listing.
- **American receipts are counted in receipts.** One stands for several shares (Shell two, HDFC
  Bank three) or for a part of one (adidas, a half), and Yahoo counts the company in either unit.
  The TradingView census gives the company's market value and the receipt's price on one row, hence
  how many receipts the company is worth: each share count that is a whole multiple or fraction of
  it (a ratio receipts are issued at, within 8 %) is divided by that ratio. When the receipt is
  not in the census, or the two agree on no whole ratio, the price-based columns are `NaN`; a
  single count that agrees is enough, and the other is dropped. The ratio also holds for the
  foreign lines under the receipt's ISIN. A line whose price is not the census's (the share
  itself, a receipt split since) is not converted, and is priced only if that gives the census's
  market value.
- **TTM**: the source (audited 10-Q or scraped) whose last quarter is the most recent wins; once
  the annual report is out, the fiscal year replaces an older window (a 10-K has no separate
  fourth quarter); a window ending more than 200 days before the price date is dropped.
- **Prices that cannot apply are not applied.** A latest fiscal period ending more than 550
  days before the price date gets no price-based column (a 2015 year at today's close is no
  P/E). A split after the period end (crawled bars' `Stock Splits`, the dump's split events)
  rebases the price on the statements' share count — skipped when Yahoo already restated it. A
  « split » that is no plain fraction (6665:1000, 1241:1000) is the price adjustment of a spin-off
  and makes no share.
- **The latest row is a year with figures.** Rows after the last year with a core flow (a half-year
  balance filed in ESEF, a year Yahoo opens with a share count) are dropped, unless that year is
  itself past the 550 days.
- **The cap census checks the share count of the day.** The company's market value over the
  line's close is the number of shares it is worth. Within 25 % of the count the price is
  multiplied by, nothing happens. Further apart, the readings of the statements' own counts are
  tried: the average or the period end, with or without the splits since the period, in thousands,
  in class A shares for Berkshire's B lines, and a whole split nobody recorded when the price broke
  by as much since the last crawled bar. One that agrees is taken — the census does not replace the count
  of the statements, as its own mixes two prices for a company listed in Hong Kong and Shanghai. The price-based
  columns are `NaN` when no reading agrees and the two are more than five times apart, when the
  price broke by a whole number nothing explains, or when the split events are more than ten days
  older than the price and the census is a whole number of times off.
- **Statements without a share count take the one of the census.** Visa and Constellation Brands
  file one per class, which the SEC's data leaves out, McDonald's its own in millions, a
  partnership in units, a European report none. `shares_outstanding_end` of the latest year is then
  the census's, and `shares_outstanding` the income over the reported earnings per share. Without
  those, it is also the census's, or `NaN` (and so is the P/E) when minority interests hold more
  than a tenth of the equity: the profit is not that of every share then, nor of the last four quarters.
- **Unit and currency sanity.** EDGAR/FSDS share counts below 10,000 are a filer's scale error
  (MCD tags millions as units) and are dropped; a period more than 1,000× off the company's
  median count likewise. When a filing and Yahoo report in different currencies (CVM in BRL,
  Yahoo in USD for VALE3.SA) — declared, or visible as values wholesale apart — the filing
  stands alone instead of being merged cell by cell. When the two have next to no figure in common
  and no constant ratio, the filing is another company's (BT's had been kept for Baxter) or has another
  perimeter, and Yahoo's stands. US listings take their statements'
  currency from the SEC directory mirror (TM files in JPY, TSM in TWD, BABA in CNY).
- **Warrants, units and rights** (a listed US base symbol + W/WS/WT/U/UN/R/RT) get no snapshot
  row: Yahoo serves them the company's statements, and ratios on their price are noise. The
  suffix only counts after a 4-letter base, Nasdaq's 5th letter (DAVEW, ACAHU): MU, PHR or DOCU
  are companies, not M + U, PH + R or DOC + U. The NYSE spelling with a separator (RAC-WS,
  KCAC-UN) counts too; share classes (BRK-B) and exchange suffixes (SAP.DE) do not. The SEC
  directory maps some to the parent's CIK
  (DAVEW): EDGAR does not serve them either.
- **Global peer group**: a listing whose region × sector has fewer than 5 peers is ranked (and
  gets its Mohanram medians) against **every** latest row, not just the other leftovers.
  `composite_rank` needs at least two pillars: a momentum-only listing (a SPAC warrant with no
  fundamentals) no longer tops the default screen.
- **ESEF**: the owners' share (`…AttributableToOwnersOfParent`) wins over the group total
  including minorities, matching EDGAR/TWSE/CVM/yfinance.

**FR** — Règles suivies par toutes les colonnes ci-dessus depuis le schéma moteur 9, complétées
en 10 (un recalcul complet les applique) :

- **L'année précédente est un exercice en arrière.** Toute croissance annuelle (`*_growth`),
  tout delta (Piotroski, Beneish, Montier, Dechow, Ohlson, Mohanram) et toute moyenne
  ouverture/clôture compare avec la période close **300 à 430 jours** plus tôt (un libellé
  d'année seul comme `2024` vaut 2024-12-31). En cas de trou — historique FSDS arrêté en 2018 à
  côté d'un crawl démarrant en 2021 — la comparaison vaut `NaN`, jamais un saut de trois ans
  présenté comme un an. Le CAGR 3 ans exige une base close 900 à 1290 jours plus tôt.
- **Une croissance exige une base positive.** `*_growth = (x − précédent) / précédent`, `NaN`
  quand le précédent est ≤ 0 : −10 → +5 n'est pas une baisse de « −150 % ». Les sorties de
  trésorerie déclarées négatives (capex, dividendes) croissent en valeur absolue.
- **Aucun multiple sur un dénominateur non positif.** P/E (BPA ≤ 0), P/B, ROE, dette/capitaux
  propres et multiplicateur de capitaux propres (capitaux propres ≤ 0), cours/flux et VE/FTO
  (FTO ≤ 0), cours/FCF (FCF ≤ 0), VE/EBIT et VE/EBITDA (≤ 0) valent `NaN` — une société en perte
  à capitaux propres négatifs ne passe plus `classic-value` ni `quality`. `earnings_yield` garde
  son signe : une perte est un rendement négatif qui classe la société dernière en value. ±∞
  n'atteint jamais le snapshot.
- **Piotroski F est maison** : chacun des neuf critères vaut `NULL` si une entrée ou l'année
  précédente manque (la première période n'a donc pas de score), et `piotroski_f` vaut `NULL`
  tant que les neuf ne sont pas décidables. Le critère accruals teste
  `operating_cashflow > net_income` sur la même base.
- **La capitalisation utilise le nombre d'actions de fin de période** (`shares_outstanding_end` :
  `OrdinarySharesNumber` / EDGAR `CommonStockSharesOutstanding`, la moyenne pondérée en repli par
  période), de même que la VE, le P/B, le BVPS de Graham, NCAV/capitalisation et le terme rachats
  du shareholder yield. Le BPA reste sur la moyenne pondérée. Le crawl enregistre la devise de
  cotation réelle de Yahoo, qui l'emporte sur la devise listée (CCEP.L est listée en EUR, sa
  devise de comptes, et cote en pence).
- **Le prix dans la devise des comptes.** Quand une source enregistre la devise de reporting
  (`_currency` ESEF ; le `financialCurrency` Yahoo du crawl — ArcelorMittal publie en USD et
  cote en EUR, BREN.JK publie en USD et cote en IDR), le prix est converti avant tout multiple,
  au cours croisé BCE ; une cotation en sous-unité (pence GBp/GBX, ZAc, ILA) est toujours
  ramenée à l'unité. Sans cours, les colonnes dépendant du prix valent `NaN`
  (`reporting_currency` indique la devise utilisée). Les valeurs crawlées avant ce changement
  n'ont pas de devise avant leur prochain crawl.
- **TTM** : la source (10-Q audité ou scrapé) dont le dernier trimestre est le plus récent
  l'emporte ; dès le rapport annuel publié, l'exercice remplace une fenêtre plus ancienne (un
  10-K n'a pas de quatrième trimestre isolé) ; une fenêtre close plus de 200 jours avant la date du prix est écartée.
- **Un prix qui ne peut pas s'appliquer n'est pas appliqué.** Une dernière période close plus
  de 550 jours avant la date du prix ne reçoit aucune colonne dépendant du prix. Une division
  d'actions après la clôture (colonne `Stock Splits` des barres crawlées, événements du dump)
  ramène le prix sur la base d'actions des comptes — sauf si Yahoo l'a déjà retraitée.
- **Cohérence d'unités et de devises.** Un nombre d'actions EDGAR/FSDS sous 10 000 est une
  erreur d'échelle du déposant (MCD déclare des millions comme unités) et est écarté ; une
  période à plus de 1 000× la médiane de la société aussi. Quand un dépôt et Yahoo publient
  dans des devises différentes (CVM en BRL, Yahoo en USD pour VALE3.SA) — déclaré ou visible
  par des valeurs en bloc éloignées —, le dépôt est pris seul plutôt que fusionné cellule par
  cellule. Les cotations US prennent la devise de leurs comptes dans le miroir de l'annuaire
  SEC (TM en JPY, TSM en TWD, BABA en CNY).
- **Warrants, unités et droits** (symbole US coté + W/WS/WT/U/UN/R/RT) n'ont pas de ligne de
  snapshot : Yahoo leur sert les comptes de la société et les ratios sur leur prix sont du
  bruit. Le suffixe ne compte qu'après une base de 4 lettres, la 5e lettre du Nasdaq (DAVEW,
  ACAHU) : MU, PHR ou DOCU sont des sociétés, pas M + U, PH + R ou DOC + U. La graphie NYSE
  avec séparateur (RAC-WS, KCAC-UN) compte aussi ; pas les classes d'actions (BRK-B) ni les
  suffixes de place (SAP.DE). L'annuaire SEC en
  rattache certains au CIK de la société (DAVEW) : EDGAR ne les sert pas non plus.
- **Groupe de pairs global** : une valeur dont le couple région × secteur compte moins de 5
  pairs est classée (et reçoit ses médianes Mohanram) contre **toutes** les dernières lignes,
  pas seulement les autres orphelines. `composite_rank` exige au moins deux piliers : une
  valeur portée par le seul momentum (un warrant de SPAC sans fondamentaux) ne domine plus
  l'écran par défaut.
- **ESEF** : la part du groupe (`…AttributableToOwnersOfParent`) l'emporte sur le total incluant
  les minoritaires, comme EDGAR/TWSE/CVM/yfinance.

---

## 22. ROIC — `roic`

**Formula**

```
tax_rate         = income_tax_expense / income_before_tax     (clipped to 0–50 %, NaN on a pretax loss)
NOPAT            = EBIT × (1 − tax_rate)
invested_capital = total_equity + total_debt − cash_and_equivalents   (averaged over the year)
roic             = NOPAT / invested_capital                   (NaN when invested capital < 10 % of total assets,
                                                               or when EBIT > 0 on an operating loss)
```

**EN** — What the operating business earns, after tax, on the capital shareholders and lenders
put in. Unlike ROE it cannot be inflated by leverage; unlike ROA it ignores idle cash. A
sustained ROIC above the cost of capital (~8–10 %) is the signature of a moat. The averaged
capital needs a prior year, so the first period is `NaN`. Capital under a tenth of total assets
is no denominator: when cash nearly cancels equity + debt (000858.SZ read 1,219×) or deposits
sit outside « debt » (banks), the quotient is a rounding residue, not a return. Above that,
**a ROIC over 100 % is what the formula says** of a company whose cash is most of its equity
(Hermès in 2023, Planisware): it earns a year's capital in a year. An EBIT that is positive on an
operating loss is a one-off gain, not a return.

**FR** — Ce que l'activité gagne, après impôt, sur le capital apporté par les actionnaires et
les prêteurs. Contrairement au ROE, le levier ne peut pas le gonfler ; contrairement au ROA, la
trésorerie dormante n'y pèse pas. Un ROIC durablement au-dessus du coût du capital (~8–10 %)
signe un avantage concurrentiel. Le capital moyen exige l'exercice précédent : la première
période vaut `NaN`. Un capital inférieur au dixième de l'actif n'est pas un dénominateur :
quand la trésorerie annule presque capitaux propres + dette (000858.SZ affichait 1 219×) ou que
les dépôts sortent de la « dette » (banques), le quotient est un résidu d'arrondi. Au-delà, **un
ROIC supérieur à 100 % est bien ce que dit la formule** d'une société dont la trésorerie fait
l'essentiel des capitaux propres (Hermès en 2023, Planisware). Un EBIT positif sur une perte
d'exploitation est un gain exceptionnel, pas une rentabilité.

---

## 23. Gross profitability — `gross_profitability`

**Formula** — `gross_profit / total_assets`

**EN** — Novy-Marx (2013, *The Other Side of Value*): gross profit scaled by assets predicts
returns as well as book-to-market, and it is measured above the lines (R&D, SG&A, D&A) where
accounting choices distort earnings. Compare within an industry: asset-light businesses score
structurally higher.

**FR** — Novy-Marx (2013) : la marge brute rapportée à l'actif prédit les rendements aussi bien
que le book-to-market, et se mesure au-dessus des lignes (R&D, frais généraux, amortissements)
où les choix comptables déforment le résultat. À comparer au sein d'un secteur : les modèles
peu capitalistiques ressortent structurellement plus haut.

---

## 24. Net share issuance — `net_share_issuance`

**Formula** — `shares_outstanding_end / prior-year shares_outstanding_end − 1` (period-end
count, the weighted average as a fallback; NaN across a calendar gap, and when the count
halves or doubles — a split, a merger or a unit change between filings, not issuance)

**EN** — Positive = the share count grew (dilution: options, acquisitions paid in stock, capital
raises); negative = net buybacks. Persistent dilution is one of the most reliable negative
signals in the equity literature (Pontiff & Woodgate 2008); the grid colors dilution red.

**FR** — Positif = le nombre d'actions a augmenté (dilution : stock-options, acquisitions payées
en titres, augmentations de capital) ; négatif = rachats nets. Une dilution persistante est l'un
des signaux négatifs les plus robustes de la littérature (Pontiff & Woodgate 2008) ; la grille
colore la dilution en rouge.

---

## 25. Free-cash-flow consistency — `positive_fcf_years_5y`

**Formula** — the number of fiscal years with `free_cash_flow > 0` among the last five
reported; `NaN` until three years are reported (never extrapolated).

**EN** — One good year proves little; a business that converts earnings into cash year after
year is the one that can fund dividends, buybacks and growth without the market's permission.
Yahoo-only listings carry ~4 annual periods, audited EDGAR listings up to 8.

**FR** — Une bonne année ne prouve pas grand-chose ; une entreprise qui transforme ses bénéfices
en trésorerie année après année peut financer dividendes, rachats et croissance sans dépendre du
marché. Les valeurs Yahoo seules portent ~4 exercices, les valeurs EDGAR auditées jusqu'à 8.

---

## 26. Altman Z″ — `altman_z_double_prime`

**Formula**

```
Z″ = 6.56·(working_capital / TA) + 3.26·(retained_earnings / TA)
   + 6.72·(EBIT / TA) + 1.05·(total_equity / total_liabilities)
```

**EN** — Altman's 2002 revision for non-manufacturers and emerging markets: the sales/assets
term (an industry artefact) is dropped and the market value of equity is replaced by **book**
equity, so it scores any company with a balance sheet — no price needed. Zones: **> 2.60 safe,
1.10–2.60 grey, < 1.10 distress**. Prefer it to the classic `altman_z` for services, retail,
software and non-US listings.

**FR** — La révision 2002 d'Altman pour les non-industriels et les marchés émergents : le terme
ventes/actif (un artefact sectoriel) disparaît et la capitalisation est remplacée par les
capitaux propres **comptables** ; il note donc toute société dotée d'un bilan, sans cours.
Zones : **> 2,60 sûr, 1,10–2,60 gris, < 1,10 détresse**. À préférer au `altman_z` classique pour
les services, la distribution, le logiciel et les cotations hors US.

---

## 27. CROIC — `croic`

**Formula** — `free_cash_flow / invested_capital`, with the invested capital of `roic`
(§22: `total_equity + total_debt − cash_and_equivalents`, averaged over the year, `NaN` under
10 % of total assets)

**EN** — Cash return on invested capital: the same denominator as ROIC, with the free cash
flow the business actually produced in place of an after-tax accounting profit. Read the two
side by side: a high ROIC that CROIC never follows is an accrual story (capitalised costs,
receivables that do not collect). Cash-cow screens commonly ask for **≥ 15 %**. A cash burner
reads negative; the first period is `NaN` (no opening capital).

**FR** — Rendement cash du capital investi : le dénominateur du ROIC, avec le free cash flow
réellement produit à la place d'un résultat comptable après impôt. À lire côte à côte : un
ROIC élevé que le CROIC ne suit jamais est une histoire d'accruals (coûts capitalisés,
créances qui ne rentrent pas). Les écrans « cash cows » demandent couramment **≥ 15 %**. Une
société qui brûle du cash lit négatif ; la première période vaut `NaN`.

---

## 28. Net operating assets — `net_operating_assets`

**Formula**

```
NOA                  = operating assets − operating liabilities
                     = total_debt + total_equity − cash_and_equivalents
net_operating_assets = NOA / total_assets(prior year)
```

**EN** — Hirshleifer, Hou, Teoh & Zhang (2004, *Do investors overvalue firms with bloated
balance sheets?*): NOA is the cumulative gap between accounting profits and free cash flow,
and firms with high NOA relative to their opening assets earn **lower** returns for years
afterwards. Lower is leaner; the paper's decile medians run from about 0.26 to about 1.45, and
a net-cash company reads negative. The first period is `NaN` (no opening balance sheet), and
so is a year in which the balance sheet grew more than tenfold (a shell that merged, a SPAC
that raised its trust): there is no comparable opening base.

**FR** — Hirshleifer, Hou, Teoh & Zhang (2004) : les NOA sont l'écart cumulé entre profits
comptables et free cash flow, et les sociétés aux NOA élevés rapportés à l'actif d'ouverture
affichent des rendements **plus faibles** pendant des années. Plus bas = bilan plus léger ;
les médianes par décile du papier vont d'environ 0,26 à environ 1,45, et une société en
trésorerie nette lit négatif. La première période vaut `NaN`, de même qu'un exercice où le
bilan a plus que décuplé (coquille fusionnée, SPAC ayant levé son trust) : pas de base
d'ouverture comparable.

> **Caveats · Nuances** — The paper also strips short-term investments from operating assets
> and treats minority interest and preferred stock as financing. Those three lines are too
> thinly populated across sources to subtract without nulling the column, so crible uses the
> invested capital of `roic`: NOA is slightly overstated for a company holding large marketable
> securities. · Le papier retire aussi les placements à court terme et traite intérêts
> minoritaires et actions de préférence comme du financement ; ces lignes sont trop peu
> renseignées pour être soustraites sans vider la colonne : les NOA sont légèrement surestimés
> pour une société détenant beaucoup de titres de placement.

---

## 29. Cash runway — `cash_runway_years`

**Formula** — `cash_and_equivalents / −free_cash_flow`, defined only when
`free_cash_flow < 0` (and the reported cash is not negative)

**EN** — Years of cash left at last year's burn rate. It exists for cash burners only: a
company that generates cash has no runway to count, so the column is `NaN` there (never
infinity) — filter on it to select burners. **Under 1** is the going-concern horizon
(flagged); under 1.5 usually means a capital raise is already being prepared. It ignores
undrawn credit lines and marketable securities, so it is a floor, not a forecast. It is a
burn-versus-cash measure, not a solvency model: a utility that funds its capex with debt
reads short while its operations earn cash — the *Short cash runway* preset therefore also
asks for `operating_cashflow < 0`.

**FR** — Années de trésorerie restantes au rythme de consommation du dernier exercice. Défini
pour les seules sociétés qui brûlent du cash : celle qui en génère n'a pas de piste à compter,
la colonne y vaut `NaN` (jamais l'infini) — filtrer dessus sélectionne les consommatrices.
**Moins de 1** est l'horizon de continuité d'exploitation (signalé) ; sous 1,5 une levée est
généralement déjà en préparation. Lignes de crédit non tirées et titres de placement sont
ignorés : c'est un plancher, pas une prévision. C'est une mesure consommation/trésorerie, pas
un modèle de solvabilité : une utility qui finance son capex par la dette lit court alors que
son exploitation gagne du cash — le preset *Short cash runway* exige donc aussi
`operating_cashflow < 0`.

---

## 30. Sustainable growth rate — `sustainable_growth_rate`

**Formula** — `(net_income − |dividends_paid|) / total_equity(prior year)`

**EN** — Higgins (1977): the growth a company can fund from retained earnings alone, without
new equity and at constant leverage — return on opening equity times the retention ratio.
Revenue growing durably faster than this has to be paid for by debt or dilution. `NaN` on a
loss (a loss funds nothing), on non-positive opening equity, and when that equity is no
base — under 2 % of the opening assets, or a balance sheet that grew more than tenfold in
the year; a payout above earnings reads **negative** (the dividend eats equity). Companies
that bought back most of their equity read very high (Apple ≈ 1.6): true to the formula,
and a reminder that the constant-leverage assumption no longer describes them. A parsed cash-flow statement with no dividends line
is a non-payer — everything is retained; with no cash-flow statement the payout is unknown.

**FR** — Higgins (1977) : la croissance finançable par les seuls bénéfices mis en réserve,
sans nouveaux fonds propres et à levier constant — rentabilité des capitaux propres
d'ouverture × taux de rétention. Un chiffre d'affaires qui croît durablement plus vite doit
être payé par de la dette ou de la dilution. `NaN` en cas de perte, de capitaux propres
d'ouverture non positifs, ou trop faibles pour servir de base (moins de 2 % de l'actif
d'ouverture, ou bilan plus que décuplé dans l'exercice) ; une distribution supérieure au
bénéfice lit **négatif**. Les sociétés qui ont racheté l'essentiel de leurs fonds propres
lisent très haut (Apple ≈ 1,6) : fidèle à la formule, et signe que l'hypothèse de levier
constant ne les décrit plus. Un tableau
de flux sans ligne de dividendes est un non-payeur ; sans tableau de flux, la distribution est
inconnue.

---

## 31. Gross-margin stability — `gross_margin_stability`

**Formula** — `mean(gross_margin) / stdev(gross_margin)` over the last 8 reported years
(sample standard deviation, at least 4 years; `gross_margin = gross_profit / revenue`)

**EN** — Gray & Carlisle (*Quantitative Value*, franchise power): a margin that barely moves
across a cycle is evidence of pricing power — a moat shows up as stability as much as growth.
Higher is steadier: 10 means the margin's dispersion is a tenth of its level. `NaN` under four
years, on a loss-making gross line, and on a perfectly flat margin (nothing to divide by).
Yahoo-only listings carry ~4 annual periods, so their reading rests on the minimum; banks and
insurers report no gross profit and stay `NaN`.

**FR** — Gray & Carlisle (*Quantitative Value*, « franchise power ») : une marge qui bouge à
peine sur un cycle signe un pouvoir de fixation des prix — un avantage durable se lit autant
dans la stabilité que dans la croissance. Plus haut = plus stable : 10 signifie une dispersion
égale au dixième du niveau. `NaN` sous quatre exercices, sur une marge brute négative et sur
une marge parfaitement plate. Les cotations Yahoo seules n'ont que ~4 exercices ; banques et
assureurs ne publient pas de marge brute et restent à `NaN`.

---

## 32. Net cash to market cap — `net_cash_to_market_cap`

**Formula** — `(cash_and_equivalents − total_debt) / market_cap`

**EN** — The share of the price that is cash net of **all** debt. Positive means the market
pays for the business less than its quote suggests (at 1.0 the business comes free); negative
is net debt. It complements `ncav_to_market_cap`, which also counts inventories and
receivables nobody may be able to sell. Price-dependent: latest fiscal period only. **Above
5 the value is nulled**: net cash worth more than five times the price is a unit or currency
mismatch between the statements and the quote, never a bargain (the rule that nulls a P/E
below 1). Net debt has no floor. For banks and insurers the « cash » is largely their
customers' — read this column outside financials (the *Net cash value* preset excludes them).

**FR** — La part du cours qui est de la trésorerie nette de **toute** la dette. Positif :
le marché paie l'activité moins que ne le suggère le cours (à 1,0 l'activité est gratuite) ;
négatif : dette nette. Complète `ncav_to_market_cap`, qui compte aussi des stocks et créances
pas toujours cessibles. Dépend du cours : dernier exercice uniquement. **Au-delà de 5 la
valeur est annulée** : une trésorerie nette supérieure à cinq fois le cours est un écart
d'unité ou de devise entre les comptes et la cotation, jamais une affaire (la règle qui annule
un P/E inférieur à 1). La dette nette n'a pas de plancher. Pour les banques et assureurs, la
« trésorerie » est largement celle des clients : à lire hors financières (le preset *Net cash
value* les exclut).

---

## 33. EV / FCF — `ev_to_fcf`

**Formula** — `(market_cap + total_debt − cash_and_equivalents) / free_cash_flow`, defined
when both the enterprise value and the free cash flow are positive, and nulled at or below 1

**EN** — What the whole capital structure pays for one unit of free cash flow — the cash
counterpart of `ev_to_ebitda_ratio`, with debt already inside the multiple and capex already
paid. Lower is cheaper; 10 is a 10 % free-cash-flow yield on the enterprise. No multiple for a
cash burner or a non-positive enterprise value, and none at or below 1: a whole enterprise
priced under one year of its free cash flow is a unit or currency mismatch, like a P/E below
1. Price-dependent: latest fiscal period only.

**FR** — Ce que toute la structure de capital paie pour une unité de free cash flow — le
pendant cash de `ev_to_ebitda_ratio`, dette incluse dans le multiple et capex déjà payé. Plus
bas = moins cher ; 10 équivaut à 10 % de rendement du free cash flow sur la valeur
d'entreprise. Pas de multiple pour une société qui brûle du cash ni pour une valeur
d'entreprise non positive, ni à 1 ou en dessous : une entreprise entière valorisée moins d'un
an de son free cash flow est un écart d'unité ou de devise, comme un P/E inférieur à 1.
Dépend du cours : dernier exercice uniquement.

---

## Main listing

`main_listing` is true on exactly one symbol per company. The screener shows only those by default
(« All listings » shows the others); the CLI, the API and the MCP server take `listings = main`
and keep every listing without it. A query that names `symbol`, `isin`, `exchange`,
`main_listing` or `primary_listing` is run over all of them by the screener, the search box finds
every ticker, and a link (with a query or only a sort) or a saved screen from before the switch
keeps every listing.

**Which listings are one company.** Those with the same figures for the same year, to the unit:
net income with total assets or with revenue, or total assets alone under one ISIN or one name.
The newest years are compared first, and more than half of the listings on each side have to agree,
so that one line with the figures of two companies does not chain them. Listings that share neither
an ISIN nor a name stay apart when their total assets differ in the newest year both have
(Heineken and Heineken Holding). In doubt a company is shown twice, never hidden. A listing without a filing follows its ISIN. Share classes
(`GOOG`, `GOOGL`), preferred shares and receipts are therefore one company with the ordinary share.

**Lines that are no share of it.** A voting right, a note, a Canadian receipt or a unit is quoted
far from the share, and the company's number of shares times that price is no market value. A line
four times above or below the others has none, nor any ratio on the price.

**Which one is the main.** In this order:

1. it has a market value;
2. it is the share, not a depositary receipt;
3. it trades in the company's country;
4. it trades in the country of its ISIN;
5. it is the `primary_listing` of its ISIN (the one ranked by `cap_rank_global`);
6. the largest turnover of the last census (average volume of 30 days), in euros;
7. the shortest symbol, then the alphabet.

Two listings whose figures differ (one source before minority interests, another after, under two
names) stay two companies: a company shown twice is better than one hidden.

---

## See also · Voir aussi

The three headline scores that predate this set are documented in the code and the main README:

- **Piotroski F** (`piotroski_f`, 0–9) — nine-point fundamental strength score (section 21).
- **Altman Z** (`altman_z`) — the classic five-ratio bankruptcy Z-Score.
- **Beneish M** (`beneish_m`) — eight-variable earnings-manipulation model (`> −1.78` flags risk).

Every score above **decomposes in the company drawer** down to its component values, and every
column is filterable in the same DSL (`crible screen "…"`, the query builder, the API).
Chaque score ci-dessus **se déplie dans le tiroir société** jusqu'à ses composantes, et chaque
colonne est filtrable dans le même DSL.
