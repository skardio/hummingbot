# PMM multi-coin Bitget-papertest

De bestaande `pure_market_making`-strategie draait in tien volledig afzonderlijke instanties:
BTC, ETH, SOL, XRP en DOGE tegen USDT, telkens met ping-pong aan en uit.

Alle instanties gebruiken uitsluitend `bitget_paper_trade`. De productiebotconfig, -database en
-logs worden niet gebruikt. Elke instance heeft een eigen map onder `runtime/<instance>/`.

## Eerdere test archiveren

De afgeronde eerste BTC-run staat in
`archives/btc_usdt_pingpong_enabled_2026-12-05_13-55/` met database, configuratie en logs.

Een instance met bestaande fills wordt niet automatisch opnieuw voorbereid of gestart. Archiveer
die instance eerst naar een andere map voordat een nieuwe run met dezelfde naam wordt gemaakt.

## Voorcontrole van alle tien

```bash
cd /home/mo/repos/hummingbot
source ~/.venvs/bot/bin/activate
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py dry-run --all
```

Dit start geen processen. Het controleert per pair publieke Bitget-precision, minimumnotional,
fee-schema, 300 USDT virtueel vermogen, 50/50 startsaldo, circa 20 USDT ordergrootte en het
geheugenbudget.

Status:

```bash
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py status --all
```

## Handmatig één instance starten

```bash
cd /home/mo/repos/hummingbot
source ~/.venvs/bot/bin/activate
nohup nice -n 10 python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py \
  start --pair BTC-USDT --ping-pong enabled --headless \
  > /tmp/pmm_bitget_btc_pingpong_enabled_48h.out 2>&1 &
echo $!
```

Kies als pair `BTC-USDT`, `ETH-USDT`, `SOL-USDT`, `XRP-USDT` of `DOGE-USDT`, en als ping-pong
`enabled` of `disabled`. Verander beide velden tegelijk in dezelfde opdracht. De PID- en
processtate-lock voorkomt een tweede start van dezelfde instance.

Alle tien tegelijk kan de operator expliciet starten met:

```bash
for pair in BTC-USDT ETH-USDT SOL-USDT XRP-USDT DOGE-USDT; do
  for pingpong in enabled disabled; do
    base=$(printf '%s' "$pair" | cut -d- -f1 | tr '[:upper:]' '[:lower:]')
    nohup nice -n 10 python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py \
      start --pair "$pair" --ping-pong "$pingpong" --headless \
      > "/tmp/pmm_bitget_${base}_pingpong_${pingpong}_48h.out" 2>&1 &
  done
done
```

## Stoppen

Stop uitsluitend een instance waarvan de operator zeker weet dat deze bij deze papertest hoort:

```bash
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py \
  stop --pair BTC-USDT --ping-pong enabled
```

De launcher verstuurt SIGINT en force-killt niet. Bestaande of onbekende productieprocessen worden
niet door deze opdracht geselecteerd.

## Vergelijkbare analyse

```bash
python paper_tests/pmm_bitget_btc_48h/analyze_pmm_paper.py
```

Het script opent de instance-SQLitebestanden read-only en toont:

- startvermogen en huidige portefeuillewaarde;
- absoluut rendement;
- exacte holdbenchmark met de daadwerkelijke startbalansen;
- performance tegenover hold;
- handelsresultaat vóór fees en fees één keer;
- BUY/SELL-fills, notioneel volume en inventories;
- geobserveerde uptime.

De Hummingbot `history`-functie blijft binnen een interactieve instance beschikbaar, maar het
gezamenlijke script is de vaste vergelijking voor alle tien instanties.

## Geïsoleerd Bitget grid BUY-capexperiment

Dit gebruikt `multi_coin_grid_pro`/`spot_grid_bitget`, niet de PMM-strategie. De varianten hebben
hetzelfde paperkapitaal, dezelfde coinselectie, dezelfde 10-USDT-levelgrootte en alle overige
strategie-instellingen. Alleen `max_executed_buy_orders_per_executor` en noodzakelijke
isolatievelden verschillen.

Voorbereiden zonder starten:

```bash
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py grid-dry-run --all
```

Dit valideert:

- `bitget_paper_trade` en afwezigheid van connectorcredentialbestanden;
- effectieve BUY-cap 4/3/2 via de controllerhook;
- 300 USDT paperbalans en 10 USDT per level;
- identieke vergelijkinghash buiten cap/instance-ID;
- git-SHA en afzonderlijke runtime-, database-, log- en statepaden;
- startbudget voor maximaal drie gridprocessen plus 1 GiB reserveruimte.

Start elke variant pas handmatig en afzonderlijk:

```bash
nohup nice -n 10 python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py \
  grid-start --buy-cap 4 --headless \
  > /tmp/bitget_grid_cap4_paper.out 2>&1 &

nohup nice -n 10 python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py \
  grid-start --buy-cap 3 --headless \
  > /tmp/bitget_grid_cap3_paper.out 2>&1 &

nohup nice -n 10 python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py \
  grid-start --buy-cap 2 --headless \
  > /tmp/bitget_grid_cap2_paper.out 2>&1 &
```

Status, inclusief geobserveerde cap, open/reserved/executed maxima:

```bash
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py grid-status --all
```

Analyse gebruikt uitsluitend het gedeelde overlappende UTC-venster. Binnen dat venster worden de
bestaande Evidence Engine en EXP-003 toegepast:

```bash
python paper_tests/pmm_bitget_btc_48h/analyze_pmm_paper.py --grid
```

Stopten:

```bash
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py grid-stop --buy-cap 4
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py grid-stop --buy-cap 3
python paper_tests/pmm_bitget_btc_48h/start_pmm_paper.py grid-stop --buy-cap 2
```

De launcher verstuurt uitsluitend SIGINT en force-killt geen proces. Een bestaande runtime met
fills moet eerst worden gearchiveerd voordat hetzelfde cap-nummer opnieuw kan worden voorbereid.
