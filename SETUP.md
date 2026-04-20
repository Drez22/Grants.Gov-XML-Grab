# Grants.gov XML Extractor — Setup & Usage

## What it does

1. Fetches the grants.gov XML extract page
2. Finds the most recent `GrantsDBExtract` ZIP file
3. Downloads the ZIP (~77 MB) to `downloads/`
4. Extracts the XML inside
5. Parses the XML into a flat CSV at `output/MM_DD_YYYY_grants_gov.csv`
6. Skips re-running if the same ZIP was already processed (tracked in `last_processed.json`)

---

## Requirements

- Python 3.9 or later
- Internet access to reach grants.gov and S3

---

## Setup

```bash
# 1. (Recommended) Create a virtual environment
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS / Linux
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt
```

---

## Run

```bash
python main.py
```

Sample output:

```
2026-04-16 10:00:00  INFO     ============================================================
2026-04-16 10:00:00  INFO     Grants.gov XML Extractor
2026-04-16 10:00:00  INFO     ============================================================
2026-04-16 10:00:01  INFO     Fetching page: https://www.grants.gov/xml-extract.html
2026-04-16 10:00:02  INFO     Found 7 candidate file(s) — latest: GrantsDBExtract20260416v2.zip
2026-04-16 10:00:02  INFO     Downloading https://prod-grants-gov-chatbot.s3.amazonaws.com/...
2026-04-16 10:02:15  INFO     Download complete: downloads/GrantsDBExtract20260416v2.zip (76.7 MB)
2026-04-16 10:02:15  INFO     Extracting GrantsDBExtract20260416v2.xml ...
2026-04-16 10:02:20  INFO     Pass 1/2 — discovering columns ...
2026-04-16 10:02:22  INFO     Schema: 52 columns discovered
2026-04-16 10:02:22  INFO     Pass 2/2 — writing CSV ...
2026-04-16 10:05:10  INFO     SUCCESS
2026-04-16 10:05:10  INFO       Rows written : 74321
2026-04-16 10:05:10  INFO       Output file  : output/04_16_2026_grants_gov.csv
```

---

## Output

| Path | Description |
|------|-------------|
| `downloads/GrantsDBExtract*.zip` | Downloaded ZIP archive |
| `downloads/GrantsDBExtract*.xml` | Extracted XML file |
| `output/MM_DD_YYYY_grants_gov.csv` | Final flat CSV (UTF-8) |
| `last_processed.json` | Tracks last processed file to prevent duplicate runs |

---

## Force a re-run

Delete `last_processed.json` to make the script re-process the latest file:

```bash
# Windows
del last_processed.json

# macOS / Linux
rm last_processed.json
```

---

## Scheduling (optional)

### Windows Task Scheduler

```
Action: Start a program
Program: C:\path\to\.venv\Scripts\python.exe
Arguments: C:\path\to\grants_gov_xml\main.py
Start in: C:\path\to\grants_gov_xml
Trigger: Daily at 08:00 AM
```

### macOS / Linux cron

```cron
# Run daily at 8 AM
0 8 * * * cd /path/to/grants_gov_xml && .venv/bin/python main.py >> logs/run.log 2>&1
```

---

## CSV columns

The CSV schema is discovered dynamically from the XML on each run.
Priority columns (always first, when present):

| Column | Description |
|--------|-------------|
| `OpportunityID` | Unique numeric grant identifier |
| `OpportunityTitle` | Full grant title |
| `OpportunityNumber` | Agency-assigned opportunity number |
| `OpportunityCategory` | Category code (D=Discretionary, M=Mandatory, etc.) |
| `FundingInstrumentType` | G=Grant, CA=Cooperative Agreement, etc. |
| `CategoryOfFundingActivity` | Subject area code |
| `CFDANumbers_CFDANumber` | CFDA number(s), pipe-separated if multiple |
| `AgencyCode` | Issuing agency code |
| `AgencyName` | Issuing agency full name |
| `PostDate` | Date posted (YYYYMMDD) |
| `CloseDate` | Application deadline (YYYYMMDD) |
| `AwardCeiling` | Maximum award amount |
| `AwardFloor` | Minimum award amount |
| `EstimatedTotalProgramFunding` | Total program funding |
| `Description` | Full opportunity description |

All remaining XML fields follow alphabetically.
Missing fields are written as empty strings.
