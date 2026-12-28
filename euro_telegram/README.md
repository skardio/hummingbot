# Euro Telegram Generator

Een lokaal Python-project voor historische Euro-data, statistische analyse, combinatiegeneratie, Monte Carlo-onderzoek en Telegram-integratie.

**Belangrijk:** Euro is volledig willekeurig. Historische frequenties, Smart Spread en backtestresultaten voorspellen geen toekomstige trekking en bewijzen geen hogere jackpotkans. Gebruik dit project alleen voor analyse en reproductie, niet als beslissingssysteem voor speelbudget.

## Architectuur

```text
euro_telegram/
  data/
    euro.sqlite
    backups/
  logs/
  tests/
  euro/
    rules.py       # officiële spelregelperioden en datakwaliteit
    database.py    # SQLite, migratie, backup en datavalidatie
    scraper.py     # jaararchieven ophalen en compleet valideren
    analyzer.py    # frequenties, verwachting, variantie en z-scores
    generator.py   # Pure Random, Hot, Cold en Smart Spread
    prizes.py      # officiële prijscategorieën en analytische kansen
    simulation.py  # Monte Carlo-simulatie in begrensde NumPy-batches
    backtest.py    # walk-forward vergelijking zonder look-ahead
    telegram_*.py  # polling, retry en verzending
```

De bron is `https://www.lotto.net/eurojackpot/results/{jaar}`. De database gebruikt trekkingsdatum als unieke sleutel; een volledige nummercombinatie mag op verschillende datums voorkomen.

## Spelregels en statistiek

De historische regels zijn centraal vastgelegd in `euro/rules.py`:

| Periode | Euronummers |
|---|---:|
| 23-03-2012 t/m 09-10-2014 | 2 uit 8 |
| 10-10-2014 t/m 24-03-2022 | 2 uit 10 |
| Vanaf 25-03-2022 | 2 uit 12 |

Voor elk nummer worden berekend:

- Werkelijke frequentie.
- Verwachte frequentie: $E=\sum_t p_t$, met per trekking de kans $p_t$ volgens de geldende pool.
- Variantie: $V=\sum_t p_t(1-p_t)$.
- Aantal trekkingen waarin het nummer beschikbaar was.
- Relatieve afwijking $(O-E)/E$.
- Z-score $(O-E)/\sqrt V$.
- Tweezijdige normale p-waarde en Bonferroni-correctie over de nummers in de lijst.

Hot en Cold gebruiken de gecorrigeerde z-score en tonen geen overlappende nummers. Historische afwijkingen worden niet als bewijs voor toekomstige voorspelbaarheid gepresenteerd.

## Vier strategieën

`--count 10` betekent standaard vier lijsten met ieder 10 combinaties, dus 40 unieke combinaties totaal. Smart Spread hoort nu bij de standaardgeneratie en wordt ook naar Telegram verzonden.

| Strategie | Werking |
|---|---|
| **Pure Random** | Uniforme trekking zonder historische uitsluitingen of patroon-, som- of verdelingsfilters. Alleen volledig identieke combinaties binnen dezelfde aanvraag worden uitgesloten. |
| **Hot Numbers** | Experimentele voorkeur voor positieve, gecorrigeerde z-scores. |
| **Cold Numbers** | Experimentele voorkeur voor negatieve, gecorrigeerde z-scores. |
| **Smart Spread** | Begrensde greedy selectie uit maximaal 100 kandidaten per toegevoegde combinatie. Beloont nieuwe hoofdnummers en penaliseert overlap, herhaalde nummerparen en scheve Eurodekking. |

Alle strategieën zijn reproduceerbaar met `--seed`. Smart Spread optimaliseert uitsluitend de samenstelling van de verzameling; dit vergroot de jackpotkans niet.

## Installatie

```bash
cd euro_telegram
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -e .
```

Voor tests:

```bash
pip install -e '.[test]'
python -m pytest tests -q
```

## Configuratie

Maak `.env` vanaf `.env.example`:

```env
TELEGRAM_BOT_TOKEN=123456789:replace_with_your_bot_token
TELEGRAM_CHAT_ID=123456789
RUN_DAY=tuesday,friday
RUN_TIME=10:00
DB_PATH=data/euro.sqlite
LOG_FILE=logs/euro.log
BOT_STATE_PATH=data/telegram_offset.txt
```

`RUN_DAY` accepteert één dag of een kommagescheiden lijst. Gebruik HTTPS-proxy- of netwerkinstellingen alleen buiten dit project wanneer de VPS dat vereist; leg geen tokens in logs vast.
De project-`.gitignore` sluit `.env`, `.venv`, databases, databaseback-ups, Telegram-offsets, logs, pytest-caches en egg-info uit.
## Database en datakwaliteit

Productiecontrole met volledige historie vanaf 23-03-2012:

```bash
python -m euro check-data
```

Voor een bewust gedeeltelijke dataset, bijvoorbeeld een gerichte test of analyse:

```bash
python -m euro check-data --allow-partial-history
```

De gedeeltelijke modus verslapt alleen de eis dat de data bij de eerste trekking begint. Lege, verouderde of beschadigde data wordt nog steeds afgekeurd. De controle rapporteert ontbrekende geplande trekkingsdatums, ongeldige nummerbereiken en verschillen tussen `source_year` en de datum. De database wordt alleen bij de eerste vereiste schemamigratie aangepast.

Bij een migratie van de oude `UNIQUE`-beperking op volledige combinaties gebeurt dit transactioneel:

1. Een SQLite-back-up wordt gemaakt onder `data/backups/`.
2. De back-up krijgt een `quick_check`.
3. De data wordt naar een tijdelijke tabel gekopieerd.
4. Elke rij wordt vóór `DROP`/`RENAME` vergeleken.
5. Bij een fout wordt de transactie teruggedraaid.

De trekkingsdatum blijft uniek. Herhaal dezelfde migratie: deze wordt niet opnieuw uitgevoerd. Refresh verwerkt alleen alle gevraagde jaren tegelijk; een gedeeltelijke scrapingfout veroorzaakt geen database-update en geen succesmelding.

## Data verversen

```bash
python -m euro refresh
python -m euro refresh --full
python -m euro refresh --start-year 2024 --end-year 2026
python -m euro refresh --lookback-years 2
```

De scraper controleert per afgerond jaar alle geplande vrijdagtrekkingen en, vanaf 29 maart 2022, dinsdagtrekkingen. Nog niet afgemaakte trekkingen van vandaag worden niet als ontbrekende resultaten behandeld.

## Analyse en generatie

Statistische tabel:

```bash
python -m euro analyze
python -m euro analyze --top 6
```

Standaard vier lijsten, met `--count` als aantal combinaties per strategie:

```bash
python -m euro generate --count 10
python -m euro generate --count 10 --strategy all
```

Dit levert 10 Hot Numbers-, 10 Cold Numbers-, 10 Pure Random- en 10 Smart Spread-combinaties op: 40 totaal.

Eén specifieke strategie, met uitsluitend de gekozen groep:

```bash
python -m euro generate --count 10 --strategy random --seed 42
python -m euro generate --count 10 --strategy hot --seed 42
python -m euro generate --count 10 --strategy cold --seed 42
python -m euro generate --count 10 --strategy smart-spread --seed 42
```

## Monte Carlo-simulatie

Snelle ontwikkelrun:

```bash
python -m euro simulate --simulations 10000 --count 10 --sets-per-strategy 20 --seed 2026
```

Uitgebreid onderzoek:

```bash
python -m euro simulate --simulations 1000000 --count 10 --sets-per-strategy 20 --seed 2026 --json-out reports/monte-carlo.json
```

De tool:

- Genereert meerdere onafhankelijke sets per strategie.
- Berekent primaire betrouwbaarheidsintervallen op onafhankelijke gesimuleerde trekkingen, na middeling over de sets; herhaalde tickets en sets worden niet als onafhankelijke replicaties behandeld.
- Rapporteert setbootstrap-intervallen alleen als beschrijvende gevoeligheidsmaat.
- Past dezelfde gesimuleerde trekkingen toe op alle strategieën.
- Bepaalt alle twaalf officiële prijscategorieën.
- Rapporteert kans op minimaal één prijs, gemiddeld aantal prijzen, variantie, 95%-intervallen, nummerdekking en overlap.
- Vergelijkt Hot, Cold en Smart Spread paarsgewijs met Pure Random en past Bonferroni-correctie toe op de drie vergelijkingen.
- Verwerkt data in NumPy-chunks met laag piekgeheugen.
- Rapporteert analytische één-ticketkansen als controle.

Een miljoen simulaties is onvoldoende voor betrouwbare empirische conclusies over de jackpotkans; de kans is ongeveer $7{,}15 \times 10^{-9}$ per ticket.

## Walk-forward backtest

```bash
python -m euro backtest --count 10 --seeds 5 --seed 2026 --min-training 208 --json-out reports/backtest.json
```

Per beoogde trekking gebruikt de analyzer uitsluitend eerdere trekkingen. De historische Euro-pool wordt per datum toegepast. Iedere strategie krijgt hetzelfde aantal combinaties en dezelfde seedserie. Meerdere seeds worden per trekking gemiddeld voordat betrouwbaarheidsintervallen worden berekend. Newey-West-variantie houdt rekening met mogelijke autocorrelatie tussen opeenvolgende trek­kingen; Bonferroni corrigeert de drie strategievergelijkingen. Er worden geen financiële rendementen berekend: betrouwbare historische ticketprijzen, uitbetalingen en kosten ontbreken.

## Telegram

```bash
python -m euro telegram-check
python -m euro telegram-test
python -m euro once --count 10
python -m euro send --no-refresh --count 10
python -m euro bot --count 10
python -m euro schedule --count 10
```

`send`, `once`, `schedule` en `bot` gebruiken dezelfde standaardgeneratie. Met `--count 10` versturen ze alle vier strategieën, 40 combinaties totaal.

`/generate`, `/gen` en `generate` geven standaard vier reeksen van het gevraagde aantal combinaties: Hot Numbers, Cold Numbers, Pure Random en Smart Spread. Tijdelijke `ReadTimeout`- en `ConnectionError`-gevallen worden met retry en zonder traceback behandeld. De update-offset wordt pas opgeslagen nadat het antwoord met succes is verwerkt of verzonden. Dit geeft at-least-once gedrag; bij een timeout direct nadat Telegram het bericht wel ontving kan een antwoord theoretisch nog dubbel worden geleverd.

## Bekende beperkingen

- Geen historische, statistische of machine-learningmethode kan aantonen dat de volgende onafhankelijke trekking voorspelbaar is.
- Smart Spread verdeelt nummers, maar verhoogt de jackpotkans niet aantoonbaar.
- Monte Carlo-schattingen voor zeer zeldzame jackpotcategorieën zijn inherent onzeker.
- De walk-forward test is observationeel en kan door autocorrelatie of beperkte events onvoldoende statistisch vermogen hebben.
- Eén HTML-bron blijft afhankelijk van tijdelijke website- en netwerkbeschikbaarheid; onvolledige jaren worden daarom hard afgewezen.
- Telegram heeft geen native idempotency key voor `sendMessage`; offsetverwerking minimaliseert maar kan niet alle dubbele berichten uitsluiten.

## Snelle checks voor AI-agents

```bash
# Datakwaliteit, alleen lezen
python -m euro check-data

# Zeer goedkope simulatie
python -m euro simulate --simulations 10000 --count 10 --sets-per-strategy 20 --seed 2026

# Volledige regressietests en lint
python -m pytest tests -q
flake8 euro tests --max-line-length 120
```

Werk bij analyses uitsluitend binnen `euro_telegram/`. Wijzig de database alleen via de transactionele migratiecode. Maak geen aankoop-/budget- of tradingwijzigingen op basis van de uitkomst.
