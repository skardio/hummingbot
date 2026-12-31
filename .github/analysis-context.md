# Analysecontext — bestaande tools eerst

Gecontroleerd op 2026-11-30 tegen broncode `0d36efa9ee53c1303b48d004668a650ba198843c`. Paden zijn vanaf de repositoryroot. Dit is een wegwijzer, geen bewijs van de huidige runtime of database-inhoud. Volg [AGENTS.md](../AGENTS.md) en [copilot-instructions.md](copilot-instructions.md).

## 1. Scope en goedkoopste route

Leg eerst bot/controller, live/paper, quotevaluta, run of periode, tijdzone en vaste cutoff vast. Benoem of je op starttijd, sluitingstijd of filltijd selecteert. Hergebruik een bestaand dossier/rapport als bron, scope en actualiteit kloppen.

| Vraag | Startpunt | Alleen verdiepen wanneer nodig |
|---|---|---|
| Eén trade, P&L-verschil of exit | Beschikbaar executor-/tradedossier | Gekoppelde order-ID's, fills en gerichte eventtijdlijn |
| Waarom geen trades / feedprobleem | Runstatus en decision-/healthtelemetrie | Selectief logvenster en de betreffende bronfunctie |
| Resultaat van een cohort | `tools/evidence/cli.py` of beschikbare ARBI Analytics-samenvatting | Alleen dossiers die verschillen of kwaliteitsproblemen verklaren |
| Herstel na BUY | `PostFillRiskSnapshot` + gekoppelde fills | Bestaand herstelscript uitsluitend binnen zijn ondersteunde scope |
| Fill-risk / kooptellingen | `FillRiskSnapshot`, eventueel `tools/analyze_fill_risk.py` | Bewaak selectie- en accountingbeperkingen hieronder |
| Momentum paper | `multi_coin_grid_pro/tools/momentum_paper_analyzer.py` | Alleen MOMENTUM_PAPER-events; geen spot-gridresultaten vermengen |

Zoek met `rg` eerst naar naam/symbool; gebruik `grep`/`zgrep` als rg ontbreekt. Geen installatie nodig voor een simpele zoekactie. Lees kleine bronbereiken, geen volledige grote logs. Eén samenvatting plus relevante bewijsregels is meestal voldoende.

## 2. Evidence Engine: bestaand hulpmiddel voor cohortanalyse

Bronnen: `tools/evidence/cli.py`, `tools/evidence/db.py`, `tools/evidence/pipeline.py`, `config/evidence_policy.yaml`, `docs/EVIDENCE_SCHEMA.md`. De database wordt read-only geopend met query-only en authorizer. De CLI schrijft uitsluitend een afzonderlijk rapport als je `--json-out` opgeeft.

Vanaf de repo-root, in de bestaande projectvenv:

```bash
python -m tools.evidence.cli --help
```

Voorbeeldsjabloon; vul expliciete Unix-seconden in, geen letterlijk START/END uitvoeren:

```text
python -m tools.evidence.cli --database data/spot_grid_bitget.sqlite --controller-id spot_grid_bitget --quote USDT --period-start START_EPOCH --period-end END_EPOCH --json
```

- Periodefilter geldt voor **close_timestamp**, beide grenzen inclusief. Voor aaneengesloten halfopen perioden voorkom je dubbele grensrecords expliciet. 'Gesloten in deze periode' betekent niet 'gestart in deze run'.
- Output bevat views A/B/C, accountingchecks, fill-attributie via order-ID, configfingerprints, datakwaliteit, bootstrap en een policy-oordeel. A blijft het all-in resultaat; B is geen counterfactual 'zonder bugs'.
- Lees drempels uit de actuele policy; kopieer geen 30-trades/14-dagenregels naar agents. Bewaar policyversie en gebruikte parameters. Verander policy/drempels niet om PASS te krijgen.
- De CLI biedt geen contract-/baselineargumenten. Zonder vooraf vastgelegd experimentcontract kan hij geen PASS leveren. Een verdict is het oordeel binnen die policy, geen bewijs van toekomstige winst of vrijgave voor live.
- De Engine gebruikt onder meer opgeslagen executor-P&L en geclassificeerde restinventory. Een geslaagde identiteit is geen onafhankelijke exchange-reconciliatie; vermeld onzekerheid/heuristieken en controleer conflicten met fills.
- `--quote` is een opgegeven label, geen valutaconversie of bewezen datasetfilter. Controleer controller, connector en quote van de bron; meng geen venues/valuta's.
- Configfingerprint is geen runtime-SHA. Hij laat velden weg volgens de policy en reduceert lijsten tot hun lengte; gelijkheid bewijst geen byte-identieke configuratie.
- `input_hash` gebruikt databasebestandmetadata en policyversie, geen volledige inhoud of WAL. Gebruik hem niet alleen voor cache/reproduceerbaarheidsbewijs. Bij veranderende live data: vaste cutoff en uitleestijd; voor exact herhalen een consistente SQLite-backup naar een afzonderlijke analysebestemming. Kopieer niet alleen een actieve .sqlite zonder WAL-consistentie.

Voor één executor is een volledige Engine-run meestal onnodig. `tools/evidence/reconcile.py` is een libraryfunctie, geen zelfstandige CLI.

## 3. ARBI Analytics: optioneel beschikbare read-only tools

Gebruik deze alleen wanneer ze werkelijk in de sessie beschikbaar zijn. Onderstaande namen zijn functionele toolnamen, geen universele MCP-server-ID's. Voeg geen verzonnen MCP-wildcards toe aan agentfrontmatter. Zonder connector gebruik je de lokale tools hierboven.

Historische aansluiting: `docs/MCP/ARBI_MCP_Overdracht_2026-11-05.md`. De MCP-service staat afzonderlijk van Hummingbot; beschikbaarheid in ChatGPT bewijst geen configuratie in Copilot. De agentheaders bevatten alleen ingebouwde tools. Voeg een MCP-namespace pas toe na verificatie via de toolsconfiguratie van de gebruikte editor/harness; geen service- of tunnelherstart als onderdeel van een analyse.

| Doel | Relevante tools |
|---|---|
| Bron/schema vinden | `get_database_overview`, `get_database_schema` |
| Gesloten grids en overzicht | `get_closed_trades`, `get_performance_summary` |
| Eén dossier/context | `get_trade_dossier`, `get_executor_context` |
| BUY-/post-fillmetingen | `get_risk_snapshots` |
| Afrekening / beslissingen / regime | `get_accounting_ledger`, `get_buy_decision_history`, `get_regime_events`, `get_regime_analysis` |
| Dekking en kwaliteit | `get_data_quality_report` |

Vraag alleen benodigde databases, periodes en IDs op. Dossierpreviews kunnen worden afgekapt; haal resterende pagina's gericht op als de conclusie volledigheid vereist. Lees schema vóór generieke query's. Schaal al gedecodeerde bedragen niet opnieuw met 1e8. Een ledger-event bewijst op zichzelf geen gerealiseerde winst; behoud de bronkwalificatie voor authoritative/estimated P&L.

## 4. Bestaande scripts: belangrijke grenzen

| Hulpmiddel | Werkelijke interface / beperking op referentiecommit |
|---|---|
| `multi_coin_grid_pro/tools/analyze_bitget_recovery.py` | CLI: `--trade-db`, `--snapshot-db`, `--log-prefix`, `--run-start`, `--cutoff`. Read-only SQLite; Markdown naar stdout. Defaults en verplichte referentie-executors horen bij de run van 27–29 november 2026. **Geen generieke nieuwste-run-analyzer**: ontbrekende vaste referenties veroorzaken een fout. Verbreed een cohort niet om die check te omzeilen. |
| `tools/analyze_exp003_accumulation.py` | CLI: `--database`, `--controller-id`, `--period-start`, `--period-end`, `--latest-executors`, `--fingerprint`, `--min-unique-buys`, `--horizons`, `--bootstrap-resamples`, `--confidence`, `--seed`, `--json`. Read-only; koppelt executor → unieke BUY client-order-ID → TradeFill. Houdt partial-fill events apart, gebruikt de eerste fill per unieke order voor timing en exposure, en bootstrap per dag en pair. Observationeel: geen causaliteitsclaim. |
| `tools/analyze_exp007_breakout_costs.py` | CLI: `--markdown-out` (default `docs/research/EXP007_BREAKOUT_COST_SENSITIVITY.md`). Alleen marktdata-reads; reproduceert de vaste 20d BTC/ETH-breakout met 2020–2023 train en 2024–2026 test. Geen parameterselectie; rapporteert fee/slippage-sensitiviteit en break-even per zijde. Dagcandle-uitvoering is geen Level-2-replay. |
| `tools/analyze_trading_performance.py` | CLI: `--db`, `--start`, `--end`, `--top`. Historische fallback koppelt op pair/tijd en gebruikt floats; SQLite wordt zonder mode=ro geopend. Exploratief, niet automatisch de financiële waarheid. Gebruik een consistente analysekopie bij de strikte read-only werkwijze. |
| `tools/analyze_fill_risk.py` | CLI: `--db`, `--start`, `--end`, `--log-file`, `--snapshot-db`. Snapshotmodus leest FillRiskSnapshot, niet de periodieke PostFillRiskSnapshot; --start/--end worden daar niet toegepast. DB-modus hergebruikt de legacy performance-analyzer. |
| `multi_coin_grid_pro/tools/momentum_paper_analyzer.py` | Parsermodule; geen eigen command-line interface. Gebruik een bestaande aanroeper indien passend; behandel paper niet als live. |
| `paper_tests/pmm_bitget_btc_48h/analyze_pmm_paper.py --grid` | Read-only vergelijking van de drie geïsoleerde Bitget grid-paperinstances in hun gedeelde UTC-venster. Hergebruikt Evidence Engine en EXP-003; vereist de drie `grid_runtime/*/run_manifest.json`-bestanden en bijbehorende `data/spot_grid_bitget.sqlite`. Geen netwerk of live keys nodig, behalve dat de PMM-modus zonder `--grid` actuele publieke prijzen gebruikt. |

Herstelscript: midpoint-reconstructie, veronderstelde toekomstige SELL-fee 0,1%, vaste referentie-P&L-check. Het meet niet automatisch iedere BUY-fase of ieder intratick herstel. Open-executorkoppeling op pair/tijd is ambigu bij overlap. Controleer deze aannames voordat je een rapport hergebruikt. Een ontbrekende capability is een afgebakend vervolgwerkpunt; maak niet automatisch een tweede analyzer.

## 5. Bronnen en padcontrole

Deze paden zijn aanknopingspunten; bevestig effectieve config en aanwezige bestanden voordat je queryt. Databasebestanden kunnen buiten Git staan.

| Bot | Config | Trade-DB |
|---|---|---|
| Bitget spot | `multi_coin_grid_pro/spot_bitget/config/spot_grid_bitget.yaml` | `data/spot_grid_bitget.sqlite` |
| Kraken EUR | `multi_coin_grid_pro/config/spot_grid_kraken_eur.yaml` | `data/multi_coin_grid_v2.sqlite` |
| Kraken USD | `multi_coin_grid_pro/config/spot_grid_kraken_usd.yaml` | `data/multi_coin_grid_v2_usd.sqlite` |
| OKX spot | `multi_coin_grid_pro/spot_okx/config/spot_grid_okx.yaml` | `data/spot_grid_okx.sqlite` |

Voor Bitget is controller_id doorgaans spot_grid_bitget; bevestig dit in de bron. Quotevaluta voor andere bots niet afleiden uit hun naam.

- `data/fill_risk_snapshots.db`: inspecteer FillRiskSnapshot en PostFillRiskSnapshot; koppel op executor-ID en eventueel bot-instance.
- `data/trading_decision_telemetry_spot_grid_bitget.db`: inspecteer decisions/executor_events en hun schema, niet aannemen dat ieder event ook tekstlog heeft.
- `logs/logs_spot_grid_bitget_*.log*`, `logs/bitget_multi_coin_grid_report_*.log`, eventueel `logs/archive/bitget/`: selecteer run én tijddekking. Andere bots hebben hun eigen prefix.
- Events/cooldowns kunnen gedeelde opslag hebben; filter op instance/controller waar beschikbaar. Lees hun effectieve pad uit config/initialisatie.

## 6. Read-only queries en definities

Gebruik SQLite `mode=ro` of CLI `-readonly`; controleer eerst dat het bestand bestaat. Geen migraties, PRAGMA-writes of live tabelwijzigingen. Voor een eigen verbinding is `PRAGMA query_only=ON` aanvullend toegestaan; het wijzigt geen productieschema.

```bash
sqlite3 -readonly data/spot_grid_bitget.sqlite '.schema Executors'
sqlite3 -readonly data/spot_grid_bitget.sqlite '.schema TradeFill'
```

Controleer schema/serialisatie voordat je berekent. In de geverifieerde TradeFill-opslag zijn amount, price en trade_fee_in_quote geschaald met **1e8**; SQL gebruikt de REAL-literal 1e8 om integerdeling te voorkomen. Executors gebruiken doorgaans epochseconden, TradeFill/Order milliseconden. Bewaar UTC voor berekeningen en vermeld de lokale tijdzone expliciet.

- Een fill is een uitvoering, een order kan meerdere fills hebben, een executor kan meerdere orders hebben. Dedupeer met aanwezige event-/exchange-trade-ID en order-ID; niet op alleen tijd/prijs.
- Koppel executors via hun vastgelegde order-ID's. Coin + venster is hoogstens een gelabelde benadering.
- Netto base = gekochte base minus basefees minus verkochte/overgedragen base, met eventuele SELL-basefees en aantoonbare correcties. Bruto BUY minus SELL zonder fees is geen nettovoorraad.
- Quote-fee-equivalent dient voor kostenvergelijking; flat_fees in verschillende tokens niet optellen. Verwerk basefees precies één keer in kostbasis/resultaat.
- Voor volledig afgerekende posities vergelijk je verkoopopbrengst minus toegewezen koopkost minus nog niet verwerkte fees. Bij open inventory/dust: splits kasstroom, gerealiseerde P&L en waardering; geen verzonnen gerealiseerde winst.
- Lees close_type uit `hummingbot/strategy_v2/models/executors.py` en status uit de actuele enum/serialisatie. Gebruik niet status='COMPLETED' zonder schemabewijs. FAILED is een status/afsluitreden, geen universele restartdiagnose.
- Een schermtotaal, samenvatting en executortotaal moeten eerst dezelfde periode, scope, inventory en feebehandeling hebben. Een verschil is nog geen bug.

## 7. Herstel, regime en runtimebewijs

Effectieve `post_fill_sampling_start_fill=1` betekent meten vanaf de eerste **completed BUY**, niet vanaf iedere deelfill. Controleer de waarde per executor en de daadwerkelijk opgeslagen samples; `soft_risk_baseline_fills` is een andere instelling.

Voor een netto resterende basehoeveelheid q en nog te dekken quotekosten C is bij uitsluitend proportionele quote-SELL-fee f een indicatief break-even C / (q × (1−f)). Verwerk reeds gerealiseerde SELL-opbrengst/fees en basefees consequent; andere feevaluta/flat fees vragen een aangepast model. q=0 heeft geen resterende break-evenprijs.

Rapporteer **waargenomen** break-even met samplecadans/gaten en censoring bij volgende fill/exit/cutoff. Midpoint is geen gegarandeerde verkoopprijs; bid, depth en slippage kunnen ontbreken. Geen conclusie 'nooit hersteld' uit ontbrekende of 45–65 s gesamplede gegevens.

Entryregime komt uit het executor-/entryevent met timestamp; het huidige globale BULL/CHOP/BEAR op het scherm is geen historische entrylabel en geen bewijs van de trend van die coin.

Bewijs runtimeversie met daadwerkelijk gelogde SHA/configsnapshot indien aanwezig. Anders: processtart + beschikbare bronversie als afgeleid bewijs, exacte geladen SHA ONBEKEND. Config-hash/fingerprint is geen codeversie. Een push, mtime of nieuwe logrotatie bewijst geen herstart.

## 8. Onderhoud en afsluiten

Na een wijziging aan analyzer-CLI, schema, policy of executorsemantiek: werk alleen de relevante sectie en agent bij. Voor een nieuw duurzaam analysescript leg je doel, exacte interface/argumenten, vereiste inputs, read-only of effectgedrag, periode-/cohortscope en datakwaliteitsbeperkingen vast. Tijdelijke eenmalige scripts worden niet in de toolkeuze opgenomen en worden na gebruik verwijderd. Behandel oude rapporten als historische bronnen. Hergebruik controles wanneer inputs ongewijzigd zijn; onderzoek alleen nieuwe conflicten.

Rapporteer kort: scope/cutoff, gebruikte tool en relevante versie, datadekking/kwaliteit, bewijs, onzekerheid en volgende beslissing. Een technische fix is geen bewijs van positieve strategie-expectancy. Geen automatische tuning, blacklist, cleanup of botrestart.

### Spread/volume/bucket-cohortanalyse (Bitget en uitbreidbaar per exchange)

Gebruik `python -m multi_coin_grid_pro.tools.analyze_spread_volume_profitability --database <bot.sqlite> --recent-n 21 --json-out <pad>` voor de gesloten executors met aantoonbare entrytijd-volume/spread/buckettelemetrie. De analyzer opent uitsluitend read-only SQLite, gebruikt geen live marktdata en schrijft alleen het expliciet gevraagde JSON-rapport. Run één database/quote per analyse; combineer exchanges en valuta niet stilzwijgend. De cohort vereist `entry_risk_bucket`, `entry_bucket_volume_24h_quote`, `entry_bucket_spread_pct`, `entry_bucket_limit_quote`, `entry_financial_reservation` en `entry_effective_buy_cap`; ontbrekende historische executors worden niet teruggevuld. De tool rapporteert datadekking, reconciliatie, spread/volume-scenario's, buckets, BUY-counts, exits, chronologiesplits, day-block CI en leave-one-coin-out. Voor andere exchanges moeten `--database` en, indien aanwezig, het specifieke decision-telemetrypad gecontroleerd worden; onbewezene cross-exchangetelemetrie blijft `UNVERIFIED`. Resultaten zijn filter-simulaties op reeds uitgevoerde trades, geen volledige backtest: vrijgekomen budget, alternatieve kandidaten en gewijzigde poolselectie zijn niet gemodelleerd.

De gebalanceerde validatie gebruikt `balanced_v1m_s0.08` (voorheen `balanced_v750k_s0.08`). Dit vereist minimaal 1.000.000 aan volume in de quotevaluta en maximaal 0,08% opgeslagen spread. Vergelijk oude rapporten via de matrixsleutel `v1000000_s0.08`. Een ontbrekende spread valt onder `excluded_missing_or_open`. Een onleesbare, niet-eindige of negatieve spread valt onder `excluded_invalid_spread`. Een gemeten nul blijft geldig. De spreadanalyse per bucket berekent behoud, misgelopen winst en vermeden verlies binnen die bucket en periode. In `recent_by_bucket` is de noemer de volledige recente groep.
