# Reproduction and limitations

## Filing study

The wider audit reconciled 6,505 reported lines to common-stock totals across 13 SPY disclosures from September 2008 to March 2015. These are repeated observations. Only 20 issuers enter the return experiment. They cover roughly 24–29% of March disclosed value. Selecting a fixed roster with available histories creates survivorship risk. Delistings and corporate actions remain incompletely verified.

For each March 2011–15, divide the fund's reported value by the number of shares it held to approximate a per-share mark. Use the latest annual period from a 10-K filed before March 31. Take all three comparable diluted EPS observations from that accession. Check share basis separately. Use only a March schedule public before August. Filing dates approximate availability and marks can be stale.

Rank the mean of the three EPS values divided by price and the latest annual EPS change divided by price. Add the two midranks. Split the top five allocations equally, sharing boundary ties. Refresh each August and rebalance quarterly to those weights. Start in November 2011. The timing sensitivity refreshes each November. Costs apply to each side of a trade. Taxes, currency conversion and additional impact are omitted.

The primary rule lagged the index by 4.57 points in the first independently funded half at 25 bp. Excluding any one of AAPL, JPM, PFE or WFC and reranking reversed the full-period lead on both histories. The timing and breadth checks followed inspection of the initial results. Multiple comparisons and overlapping development periods preclude a claim of independent validation.

### Run with your own inputs

```sh
python replay.py --example > example.json
python replay.py --input example.json
```

Replace the fictional observations with appropriately licensed data. Keep the example's calendar and at least eleven issuers for the exclusion and breadth tests. Each annual row needs filing and disclosure dates, a positive USD share price and three same-basis EPS figures in chronological order. Verify the accession, identity, availability and split basis upstream. Return entries are positive three-month gross growth factors keyed by the starting month, so a 5% gain is 1.05. Zero terminal wealth and changing rosters require a different model. The index is fee-free. Exclusion results are percentage-point gaps.

Historical sources include [SPY filings](https://data.sec.gov/submissions/CIK0000884394.json), [SEC issuer facts](https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json), [Digrin adjusted prices](https://www.digrin.com/stocks/detail/AAPL/price), [ReturnsView monthly returns](https://returnsview.com/stock/AAPL/) and a [rounded S&P 500 wealth series](https://www.sec.gov/Archives/edgar/data/896162/000119312520002187/d813344dncsr.txt). The second history uses RTX for the UTX predecessor sensitivity. These histories disagree materially around February 2015. Raw vendor inputs are excluded, so the bundled demonstration cannot regenerate historical figures on its own.

## Longer study

On Linux or macOS, save these public source files locally, subject to their terms.

1. [French size and book-to-market annual portfolio tables](https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/25_Portfolios_5x5_CSV.zip) as size.zip
2. [Damodaran dividend-inclusive annual index returns](https://pages.stern.nyu.edu/~adamodar/New_Home_Page/datafile/histretSP.html) as index.html
3. [French book-to-market and operating profitability tables](https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/25_Portfolios_BEME_OP_5x5_CSV.zip) as quality.zip

```sh
python long_history.py size.zip index.html --quality quality.zip
```

Each January, weight selected cells equally. Each cell uses published value-weighted returns. The all-size rule holds the highest book-to-market quintile in every size group. Compare against all cells and the index. Since underlying turnover is unknown, model one fully funded round trip per year at 25 bp per side. Earlier-period results include additional cost scenarios. The index earned 9.68% annualized in 1961–2010. The joint high-value, high-profitability group earned 15.67% in 1966–2010 and 2.07% in 2011–15.

The script resamples paired circular five-year blocks 4,000 times. Its descriptive intervals omit model selection uncertainty. Overlapping rolling windows are dependent. This study tests a different hypothesis from the individual-stock replay. Source revisions can change results. Compare returned input digests against [the aggregate reference output](long_results.json).


---

📡 daily picks: [https://194-242-56-10.sslip.io/m/gh](https://194-242-56-10.sslip.io/m/gh)
