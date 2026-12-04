# Alectra analyzer

Helps decide whether to switch from Time-of-Use (TOU) to Tiered pricing. It reads your Alectra statement PDFs, takes the TOU kWh from each, re-prices the same usage on the Tiered plan using the OEB rates in effect on those dates, and reports how much you would have saved (or lost) per statement and cumulatively.

## Usage

Put your statement PDFs in one folder, then run either of the following.

### Docker (no Python setup)

```bash
./run.sh /path/to/statements          # a folder of PDFs
./run.sh /path/to/statement.pdf       # a single PDF
```

The shim builds the image on first use and mounts the target read-only. It also mounts your local `rates.yaml`, so rate edits apply without a rebuild. Set `REBUILD=1` to force a rebuild after editing `analyze.py`. Passing a single file mounts its parent folder (read-only), so a dedicated statements folder is tidier.

### Local Python

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python analyze.py /path/to/statements other.pdf
```

Accepts any mix of PDF files and folders.

## Example output

```
Period                       kWh    TOU $  Tiered $  Savings $  w/HST $
-----------------------------------------------------------------------
2026-10-21..11-19         1248.7   153.20    152.57       0.63     0.71
-----------------------------------------------------------------------
TOTAL                     1248.7   153.20    152.57       0.63     0.71

Tiered would have saved ~$0.63 pre-tax over 1 statement(s): consider switching.
```

Positive savings means Tiered was cheaper. Statements that can't be parsed are skipped with a warning on stderr.

## CSV output

Each run also writes `statements.csv` with one row per statement, so you can check the parsed values against your PDFs by eye:

| Column | Meaning |
|---|---|
| `file` | PDF file name |
| `period_start`, `period_end`, `days` | Billing period (end date exclusive) |
| `total_kwh` | Total kWh across all TOU lines |
| `on_peak_kwh`, `mid_peak_kwh`, `off_peak_kwh` | kWh per TOU period, summed across seasons |
| `tou_cost` | Supply cost billed on TOU ($) |
| `tiered_cost` | Supply cost re-priced on Tiered ($) |
| `tiered_saved` | `tou_cost - tiered_cost`; positive means Tiered was cheaper |

With `run.sh` the file is written to the directory you run the command from. Locally it goes to the current directory. Use `--csv path/to/file.csv` to write it elsewhere (local Python only).

## How it works

- Parses the billing period and each Summer/Winter × On/Mid/Off-peak line from the bill.
- Splits a statement that spans a season change (May 1, Nov 1) into segments, since rates and thresholds change there.
- Prices each segment on Tiered: usage up to the threshold at the Tier 1 rate, the rest at Tier 2. Thresholds are 600 kWh/month in summer and 1,000 kWh/month in winter, scaled by days in the segment.
- Compares against what you were billed on TOU. It also re-prices TOU from the rate table and warns if that differs from the bill.

## Limitations

- Only the supply (commodity) charge is compared. Delivery and regulatory charges are the same on both plans. HST is shown as a 13% estimate.
- The Ontario Electricity Rebate is not modelled. It changed on Nov 1, 2026.
- The threshold is scaled using 365/12 days per month (`DAYS_PER_MONTH`). Alectra may prorate differently, which can shift results slightly on bills far from 30 days or that straddle a season change.
- Bills on a Tiered plan have no TOU lines and are skipped.

## Rates

Rates live in `rates.yaml`, which you can edit by hand. Each entry has an inclusive `start` and `end` date:

```yaml
tou:
  - start: 2026-11-01
    end: 2027-04-30
    on_peak: 0.189
    mid_peak: 0.146
    off_peak: 0.091
tiered:
  - start: 2026-11-01
    end: 2027-04-30
    tier1: 0.112
    tier2: 0.132
thresholds:        # residential tier 1 monthly kWh
  summer: 600
  winter: 1000
```

It currently covers Nov 1, 2025 onward, from the OEB RPP price report (2025-10-17), the OEB backgrounder (2026-10-16), and Alectra's pricing pages. Every billed day of a statement must fall inside a period. Otherwise the statement is skipped with a "No rate defined for <date>" warning that lists the covered ranges, so you know when to add the next period. Overlapping periods are rejected at load time. To analyze older bills, or when the OEB sets new prices, add a block to `tou` and `tiered`. To use a different file locally, pass `--rates path/to/rates.yaml`.
