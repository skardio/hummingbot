# EXP-007 — 20-daagse breakout kostengevoeligheid

- Data: Binance spot daily candles, 2019-01-01 t/m 2026-12-03.
- Vaste selectie: `close(t) > max(close(t-20...t-1))`, uitvoering vanaf close-to-close dag t+1.
- Train: 2020-01-01 t/m 2023-12-31; onafhankelijke test: 2024-01-01 t/m 2026-12-03.
- Portfolio: 50/50 BTC-USDT en ETH-USDT; geen parameterherselectie.
- Kosten per wissel: gekozen fee + slippage, ieder aan beide orderzijden.

## Resultaten

| Fee/zijde | Slippage/zijde | Netto | CAGR | Sharpe | PF | Max DD | Kostendrag | Trades |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0.05% | 0.00% | 28.54% | 8.98% | 0.613 | 1.384 | -17.51% | 6.45% | 129 |
| 0.05% | 0.03% | 24.46% | 7.78% | 0.545 | 1.333 | -18.25% | 9.68% | 129 |
| 0.05% | 0.05% | 20.52% | 6.60% | 0.476 | 1.285 | -18.98% | 12.90% | 129 |
| 0.05% | 0.10% | 12.99% | 4.27% | 0.339 | 1.197 | -20.43% | 19.35% | 129 |
| 0.10% | 0.00% | 20.52% | 6.60% | 0.476 | 1.285 | -18.98% | 12.90% | 129 |
| 0.10% | 0.03% | 16.69% | 5.43% | 0.408 | 1.240 | -19.71% | 16.12% | 129 |
| 0.10% | 0.05% | 12.99% | 4.27% | 0.339 | 1.197 | -20.43% | 19.35% | 129 |
| 0.10% | 0.10% | 5.93% | 1.99% | 0.202 | 1.117 | -21.85% | 25.80% | 129 |
| 0.20% | 0.00% | 5.93% | 1.99% | 0.202 | 1.117 | -21.85% | 25.80% | 129 |
| 0.20% | 0.03% | 2.56% | 0.87% | 0.133 | 1.080 | -22.55% | 29.03% | 129 |
| 0.20% | 0.05% | -0.69% | -0.24% | 0.064 | 1.044 | -23.25% | 32.25% | 129 |
| 0.20% | 0.10% | -6.90% | -2.42% | -0.073 | 0.978 | -26.24% | 38.70% | 129 |

## Break-even

- Break-even totale uitvoeringskosten: **0.2446% per zijde**.
- Dat is 24.5 basispunten fee + slippage samen per orderzijde.
- Berekend door monotone bisection op netto testretour, met alle andere aannames vast.

## Datakwaliteit en beperkingen

- BTC-USDT: 2894 candles, 0 ontbrekende dagstappen, 0 duplicaten, SHA-256 `7efafcc767bad91ef36d58b34fdf3e1fca6b39bcbef197bc94660e9f040ad848`.
- ETH-USDT: 2894 candles, 0 ontbrekende dagstappen, 0 duplicaten, SHA-256 `72becbaf5bba3a8b9a21e85c410a434e06e03366050022b89e72bd3609a917b2`.

- Daily close-to-close is een uitvoeringsproxy; geen orderboek, queue, intraday timing of marktimpact.
- Resultaten zijn out-of-sample binnen de gekozen historische testperiode, geen garantie voor toekomstig gedrag.
