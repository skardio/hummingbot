# Geïsoleerde Bitget BTC-USDT PMM-papertest

Deze test gebruikt de bestaande `pure_market_making`-strategie. Zij raakt de configuratie,
database en logs van de productiebot niet. Alle runtimebestanden komen onder `runtime/`.

## Voorcontrole zonder starten

```bash
cd /home/mo/repos/hummingbot
source ~/.venvs/bot/bin/activate
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py --dry-run
```

De launcher haalt alleen openbare Bitget BTC-USDT-prijs- en symboolmetadata op. Hij berekent
de 150-USDT BTC-balans en de circa-20-USDT ordergrootte met de actuele Bitget-precision,
controleert `minTradeUSDT` en zet de huidige publieke maker-/takerfee op het geïsoleerde
connector-feeschema. Er worden bij `--dry-run` geen orders of botprocessen gestart.

## Handmatig starten

Interactieve modus (aanbevolen omdat Hummingbots bestaande `history`-analyse beschikbaar blijft):

```bash
cd /home/mo/repos/hummingbot
source ~/.venvs/bot/bin/activate
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py
```

Voor bediening zonder UI:

```bash
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py --headless
```

De launcher genereert de runtimeconfig opnieuw bij iedere start en weigert een andere connector
dan `bitget_paper_trade`. De geïsoleerde config bevat geen live connector-API-sleutels.

## Na 48 uur

Laat de interactieve sessie draaien en voer in Hummingbot uit:

```text
history -d 2 -v
```

De bestaande Hummingbot-history gebruikt de paperfills, fees en actuele paperbalansen om volume,
portfolioverandering, P&L en rendement te tonen. Gedetailleerde regels staan in de standaard
logbestanden onder `paper_tests/pmm_bitget_btc_48h/runtime/logs/`; de geïsoleerde database is
`paper_tests/pmm_bitget_btc_48h/runtime/data/pmm_bitget_btc_48h.sqlite`.

Gebruik voor een 48-uursvergelijking geen productiondatabase of gridbotlogs. Behoud de proces-
en databasesessie gedurende de test; een herstart kan een paperbalans opnieuw initialiseren.
