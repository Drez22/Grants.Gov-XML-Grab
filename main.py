#!/usr/bin/env python3
"""
main.py — Grants.gov XML Extractor

Downloads the latest GrantsDBExtract ZIP from grants.gov,
extracts the XML inside, and converts it to a flat CSV file.

Output filename format: MM_DD_YYYY_grants_gov.csv
Example:               04_16_2026_grants_gov.csv

Usage:
    python main.py

The script skips re-processing if the same ZIP was already handled
(tracked in last_processed.json).  Delete that file to force a re-run.
"""

import csv
import json
import logging
import re
import sys
import zipfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

import requests

# ---------------------------------------------------------------------------
# Configuration — adjust these if needed
# ---------------------------------------------------------------------------

# Page that lists the available ZIP files
PAGE_URL = "https://www.grants.gov/xml-extract.html"

# Fallback S3 base URL in case full URLs aren't embedded in the page HTML
FALLBACK_BASE_URL = "https://prod-grants-gov-chatbot.s3.amazonaws.com/extracts/"

# Where to save the downloaded ZIP and extracted XML
DOWNLOAD_DIR = Path("downloads")

# Where to write the final CSV
OUTPUT_DIR = Path("output")

# Tracks the last successfully processed file so we can skip re-runs
STATE_FILE = Path("last_processed.json")

# How many OpportunityDetail records to scan when discovering CSV columns.
# More records = better schema coverage but slower first pass.
SCHEMA_SAMPLE_SIZE = 1_000

# XML record element names to collect.  The grants.gov extract contains two:
#   OpportunitySynopsisDetail_1_0  — active/closed opportunities
#   OpportunityForecastDetail_1_0  — forecasted (pre-posted) opportunities
# Both are flattened into the same CSV with a "RecordType" column prepended.
RECORD_TAGS = {"OpportunitySynopsisDetail_1_0", "OpportunityForecastDetail_1_0"}

# Columns that should appear first in the output CSV (in this order).
# Any discovered column not listed here is appended alphabetically.
PRIORITY_COLUMNS = [
    "RecordType",
    "OpportunityID",
    "OpportunityTitle",
    "OpportunityNumber",
    "OpportunityCategory",
    "OpportunityCategory_Description",
    "FundingInstrumentType",
    "CategoryOfFundingActivity",
    "CategoryExplanation",
    "CFDANumbers_CFDANumber",
    "EligibleApplicants",
    "AdditionalInformationOnEligibility",
    "AgencyCode",
    "AgencyName",
    "PostDate",
    "CloseDate",
    "ArchiveDate",
    "LastUpdatedDate",
    "AwardCeiling",
    "AwardFloor",
    "EstimatedTotalProgramFunding",
    "ExpectedNumberOfAwards",
    "CostSharingOrMatchingRequirement",
    "Description",
]

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# XML helpers
# ---------------------------------------------------------------------------

def strip_ns(tag: str) -> str:
    """
    Remove an XML namespace prefix from a tag name.
    '{http://example.com/schema}TagName'  →  'TagName'
    """
    return tag.split("}", 1)[1] if "}" in tag else tag


def flatten_opportunity(elem) -> dict:
    """
    Recursively flatten a single grant record XML element into a
    plain {column_name: value} dict suitable for writing to a CSV row.

    A "RecordType" key is always added with the short record type name:
      "Synopsis"  for OpportunitySynopsisDetail_1_0
      "Forecast"  for OpportunityForecastDetail_1_0

    Rules:
    - Leaf nodes  →  their tag becomes the column key, their text the value.
    - Nested nodes →  keys are underscore-joined paths, e.g. Parent_Child.
    - Repeated same-tag siblings  →  values are joined with " | ".

    Example XML fragment:
        <CFDANumbers>
            <CFDANumber>93.000</CFDANumber>
            <CFDANumber>93.001</CFDANumber>
        </CFDANumbers>
    becomes:
        {"CFDANumbers_CFDANumber": "93.000 | 93.001"}
    """

    def _recurse(node, prefix: str) -> dict:
        """
        Returns {key: [value, ...]} where values are already-joined strings
        from deeper recursion.  The caller collapses same-key lists.
        prefix is the dot-path built so far; empty string at the root level
        so the record-type container tag is never included in column names.
        """
        children = list(node)

        if not children:
            # Leaf node: use the accumulated prefix as the column key
            key = prefix if prefix else strip_ns(node.tag)
            text = (node.text or "").strip()
            return {key: [text]}

        accumulated = defaultdict(list)
        for child in children:
            child_tag = strip_ns(child.tag)
            # Build path: skip the empty root prefix so we don't get a
            # leading underscore or the record-type name in column names
            child_prefix = f"{prefix}_{child_tag}" if prefix else child_tag
            for k, vals in _recurse(child, child_prefix).items():
                accumulated[k].extend(vals)

        return dict(accumulated)

    root_tag = strip_ns(elem.tag)
    # Pass empty prefix so the record element name is NOT included in keys
    raw = _recurse(elem, "")

    # Map the verbose tag name to a short human-readable label
    record_type_map = {
        "OpportunitySynopsisDetail_1_0": "Synopsis",
        "OpportunityForecastDetail_1_0": "Forecast",
    }

    result = {"RecordType": record_type_map.get(root_tag, root_tag)}
    for k, vals in raw.items():
        non_empty = [v for v in vals if v]
        result[k] = " | ".join(non_empty)

    return result


# ---------------------------------------------------------------------------
# Step 1 — Find the latest ZIP URL
# ---------------------------------------------------------------------------

def get_latest_zip_url(page_url: str) -> tuple:
    """
    Fetch the grants.gov XML extract page and return (url, filename) for
    the most recent GrantsDBExtract ZIP.

    The page embeds file listings in a Vue/Nuxt __NUXT__ state object and
    also as plain anchor hrefs, so we search the raw HTML for any URL or
    filename matching the GrantsDBExtract pattern, then sort by the embedded
    date (YYYYMMDD) and version number to find the latest.
    """
    log.info("Fetching page: %s", page_url)

    try:
        resp = requests.get(
            page_url,
            timeout=30,
            headers={"User-Agent": "Mozilla/5.0 (compatible; grants-gov-extractor/1.0)"},
        )
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"Failed to fetch grants.gov page: {exc}") from exc

    html = resp.text

    # Strategy 1: find complete S3 URLs embedded in the HTML
    full_urls = list(set(
        re.findall(r'https?://[^\s"\'<>]*GrantsDBExtract\d{8}v\d+\.zip', html)
    ))

    if full_urls:
        urls = full_urls
    else:
        # Strategy 2: find just the filename fragments and reconstruct URLs
        log.warning("No full URLs found in page source — trying filename fallback")
        fragments = re.findall(r'GrantsDBExtract(\d{8})v(\d+)\.zip', html)
        if not fragments:
            raise RuntimeError(
                "No GrantsDBExtract ZIP files found on the page. "
                "The grants.gov page structure may have changed."
            )
        urls = [
            f"{FALLBACK_BASE_URL}GrantsDBExtract{date}v{ver}.zip"
            for date, ver in fragments
        ]

    def _sort_key(url: str):
        """Sort by embedded date (YYYYMMDD) then version number, descending."""
        m = re.search(r'GrantsDBExtract(\d{8})v(\d+)', url)
        return (m.group(1), int(m.group(2))) if m else ("0", 0)

    urls.sort(key=_sort_key, reverse=True)
    latest_url = urls[0]
    filename = latest_url.rsplit("/", 1)[-1]

    log.info("Found %d candidate file(s) — latest: %s", len(urls), filename)
    return latest_url, filename


# ---------------------------------------------------------------------------
# Step 2 — State tracking (skip if already processed)
# ---------------------------------------------------------------------------

def already_processed(filename: str) -> bool:
    """
    Return True if this exact ZIP filename was already successfully
    downloaded and converted.  State is stored in last_processed.json.
    """
    if not STATE_FILE.exists():
        return False
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return state.get("last_file") == filename
    except (json.JSONDecodeError, OSError):
        return False


def mark_processed(filename: str) -> None:
    """Persist the filename as the last successfully processed file."""
    state = {
        "last_file": filename,
        "processed_at": datetime.now().isoformat(),
    }
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    log.info("State saved → %s", STATE_FILE)


# ---------------------------------------------------------------------------
# Step 3 — Download the ZIP
# ---------------------------------------------------------------------------

def download_zip(url: str, dest_path: Path) -> None:
    """
    Stream-download a ZIP from url to dest_path in 1 MB chunks so the
    ~77 MB file never has to live entirely in memory.

    Logs progress as each chunk is written.  Deletes the partial file
    if the download fails mid-way.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    log.info("Downloading %s", url)
    log.info("Saving to   %s", dest_path)

    try:
        with requests.get(
            url,
            stream=True,
            timeout=300,
            headers={"User-Agent": "Mozilla/5.0 (compatible; grants-gov-extractor/1.0)"},
        ) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("Content-Length", 0))
            downloaded = 0
            chunk_size = 1024 * 1024  # 1 MB

            with open(dest_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=chunk_size):
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total:
                            pct = downloaded / total * 100
                            log.info(
                                "  Progress: %.1f / %.1f MB  (%.0f%%)",
                                downloaded / 1e6,
                                total / 1e6,
                                pct,
                            )
    except Exception:
        # Clean up any partial file so a retry starts fresh
        if dest_path.exists():
            dest_path.unlink()
            log.warning("Partial download removed: %s", dest_path)
        raise

    log.info(
        "Download complete: %s (%.1f MB)",
        dest_path,
        dest_path.stat().st_size / 1e6,
    )


# ---------------------------------------------------------------------------
# Step 4 — Extract the XML from the ZIP
# ---------------------------------------------------------------------------

def extract_xml_from_zip(zip_path: Path, extract_dir: Path) -> Path:
    """
    Open the ZIP archive and extract the first .xml file found inside.
    Returns the path to the extracted XML file.
    """
    extract_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        xml_names = [n for n in zf.namelist() if n.lower().endswith(".xml")]
        if not xml_names:
            raise RuntimeError(
                f"No .xml file found inside {zip_path.name}. "
                "The ZIP structure may have changed."
            )
        xml_name = xml_names[0]
        log.info("Extracting %s from %s ...", xml_name, zip_path.name)
        zf.extract(xml_name, extract_dir)

    xml_path = extract_dir / xml_name
    log.info(
        "Extracted: %s (%.1f MB uncompressed)",
        xml_path,
        xml_path.stat().st_size / 1e6,
    )
    return xml_path


# ---------------------------------------------------------------------------
# Step 5 — Parse XML → flat CSV
# ---------------------------------------------------------------------------

def parse_grants_date(raw: str):
    """
    Parse a grants.gov date string (MMDDYYYY) into a date object.
    Pads to 8 digits with a leading zero to handle cases where the XML
    drops a leading zero (e.g. '1152014' instead of '01152014').
    Returns None if the string is missing or malformed.
    """
    raw = (raw or "").strip()
    if len(raw) == 7:
        raw = "0" + raw   # restore stripped leading zero
    if len(raw) == 8:
        try:
            return datetime.strptime(raw, "%m%d%Y").date()
        except ValueError:
            pass
    return None


# Date fields to reformat in the CSV output
DATE_FIELDS = {"PostDate", "CloseDate", "ArchiveDate", "LastUpdatedDate"}

# ---------------------------------------------------------------------------
# Eligible applicant code → human-readable label
# ---------------------------------------------------------------------------

ELIGIBLE_APPLICANT_CODES = {
    "00": "State governments",
    "01": "County governments",
    "02": "City or township governments",
    "04": "Special district governments",
    "05": "Independent school districts",
    "06": "Public and State controlled institutions of higher education",
    "07": "Native American tribal governments (Federally recognized)",
    "08": "Public housing authorities / Indian housing authorities",
    "11": "Native American tribal organizations (other than Federally recognized)",
    "12": "Nonprofits with 501(c)(3) IRS status (other than higher ed)",
    "13": "Nonprofits without 501(c)(3) IRS status",
    "20": "Private institutions of higher education",
    "21": "Individuals",
    "22": "For-profit organizations other than small businesses",
    "23": "Small businesses",
    "25": "Others (see AdditionalInformationOnEligibility)",
    "99": "Unrestricted",
}


CATEGORY_OF_FUNDING_CODES = {
    "AG":  "Agriculture",
    "AR":  "Arts",
    "BC":  "Business and Commerce",
    "CD":  "Community Development",
    "CP":  "Consumer Protection",
    "DPR": "Disaster Prevention and Relief",
    "ED":  "Education",
    "EIC": "Employment, Labor, and Training",
    "ELT": "Energy",
    "EN":  "Environment",
    "ENV": "Environment",
    "FN":  "Food and Nutrition",
    "HL":  "Health",
    "HO":  "Housing",
    "HU":  "Humanities",
    "IIJ": "Income Security and Social Services",
    "IS":  "Information and Statistics",
    "ISS": "Income Security and Social Services",
    "LJL": "Law, Justice, and Legal Services",
    "NR":  "Natural Resources",
    "O":   "Other",
    "OZ":  "Opportunity Zones",
    "RA":  "Recovery Act",
    "RD":  "Regional Development",
    "ST":  "Science and Technology",
    "T":   "Transportation",
    "ACA": "Affordable Care Act",
}


def decode_category_of_funding(raw: str) -> str:
    """
    Translate pipe-separated CategoryOfFundingActivity codes into
    human-readable labels separated by semicolons.

    Example:
        "HL | ED"  →  "Health; Education"

    Codes not in the lookup table are left as-is.
    """
    if not raw or not raw.strip():
        return raw
    labels = []
    for code in raw.split("|"):
        code = code.strip()
        labels.append(CATEGORY_OF_FUNDING_CODES.get(code, code))
    return "; ".join(labels)


def decode_eligible_applicants(raw: str) -> str:
    """
    Translate the pipe-separated numeric codes in EligibleApplicants into
    human-readable labels separated by semicolons.

    Example:
        "00 | 01 | 25"  →  "State governments; County governments; Others (see AdditionalInformationOnEligibility)"

    Codes not found in the lookup table are left as-is so no data is lost.
    """
    if not raw or not raw.strip():
        return raw
    labels = []
    for code in raw.split("|"):
        code = code.strip()
        labels.append(ELIGIBLE_APPLICANT_CODES.get(code, code))
    return "; ".join(labels)

def normalize_dates(record: dict) -> dict:
    """
    Convert all date fields from the raw MMDDYYYY XML format (which sometimes
    arrives as 7 digits with a stripped leading zero) to ISO YYYY-MM-DD format.
    Fields that are empty or unparseable are left as-is.
    """
    for field in DATE_FIELDS:
        if field in record and record[field].strip():
            parsed = parse_grants_date(record[field])
            if parsed is not None:
                record[field] = parsed.strftime("%Y-%m-%d")
    return record


def is_open(record: dict, today) -> bool:
    """
    Return True if the record passes all three date filters.

    Rules (missing/unparseable dates are never grounds for dropping a row):

    1. CloseDate  — must be >= today, or absent
    2. ArchiveDate — must be >= today, or absent
    3. PostDate   — year must be >= (current year - 3), or absent
    """
    # Filter 1: CloseDate must not be in the past
    close_date = parse_grants_date(record.get("CloseDate", ""))
    if close_date is not None and close_date < today:
        return False

    # Filter 2: ArchiveDate must not be in the past
    archive_date = parse_grants_date(record.get("ArchiveDate", ""))
    if archive_date is not None and archive_date < today:
        return False

    # Filter 3: PostDate year must be within the last 3 years
    post_date = parse_grants_date(record.get("PostDate", ""))
    if post_date is not None and post_date.year < today.year - 3:
        return False

    return True


def xml_to_csv(xml_path: Path, csv_path: Path) -> int:
    """
    Parse a grants.gov GrantsDBExtract XML file and write a flat CSV.

    Filter applied: only records whose CloseDate is today or in the future
    are written.  Records with a missing/unparseable CloseDate are kept.

    Two-pass approach (needed for correct CSV headers):
      Pass 1 — scan the first SCHEMA_SAMPLE_SIZE records to discover all
               column names that appear in the data.
      Pass 2 — iterate every record, apply the date filter, and write rows.

    Uses ET.iterparse so even a 500+ MB XML file is processed with
    constant memory: each record element is cleared from the tree immediately
    after it's processed.

    Returns the number of data rows written.
    """
    today = datetime.now().date()
    log.info("Filtering records — rules applied:")
    log.info("  CloseDate   >= %s  (or absent)", today)
    log.info("  ArchiveDate >= %s  (or absent)", today)
    log.info("  PostDate year >= %d  (or absent)", today.year - 3)

    # --- Pass 1: discover columns ---
    log.info(
        "Pass 1/2 — discovering columns (sampling up to %d records) ...",
        SCHEMA_SAMPLE_SIZE,
    )
    all_keys: set = set()
    sampled = 0

    context = ET.iterparse(str(xml_path), events=("end",))
    for _event, elem in context:
        if strip_ns(elem.tag) in RECORD_TAGS:
            record = flatten_opportunity(elem)
            all_keys.update(record.keys())
            sampled += 1
            elem.clear()  # free memory immediately
            if sampled >= SCHEMA_SAMPLE_SIZE:
                break
    del context  # close the file handle

    if not all_keys:
        raise RuntimeError(
            f"No grant record elements found in the XML. "
            f"Expected tags: {RECORD_TAGS}. "
            f"The XML structure may have changed — check the file manually."
        )

    log.info(
        "Schema: %d columns discovered from %d sampled records",
        len(all_keys),
        sampled,
    )

    # Build column order: priority list first, then everything else alphabetically
    ordered = [c for c in PRIORITY_COLUMNS if c in all_keys]
    remainder = sorted(all_keys - set(ordered))
    columns = ordered + remainder

    # --- Pass 2: write CSV ---
    log.info("Pass 2/2 — writing CSV ...")
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    rows_written = 0
    rows_skipped = 0

    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()

        context = ET.iterparse(str(xml_path), events=("end",))
        for _event, elem in context:
            if strip_ns(elem.tag) in RECORD_TAGS:
                record = flatten_opportunity(elem)
                elem.clear()  # free memory before any early-continue

                # Filter first — uses raw MMDDYYYY format for parsing
                if not is_open(record, today):
                    rows_skipped += 1
                    continue

                # Reformat dates to YYYY-MM-DD now that filtering is done
                normalize_dates(record)

                # Translate EligibleApplicants codes to readable labels
                if "EligibleApplicants" in record:
                    record["EligibleApplicants"] = decode_eligible_applicants(
                        record["EligibleApplicants"]
                    )

                # Translate CategoryOfFundingActivity codes to readable labels
                if "CategoryOfFundingActivity" in record:
                    record["CategoryOfFundingActivity"] = decode_category_of_funding(
                        record["CategoryOfFundingActivity"]
                    )

                # Missing fields default to empty string (not None / "N/A")
                row = {col: record.get(col, "") for col in columns}
                writer.writerow(row)
                rows_written += 1
                if rows_written % 5_000 == 0:
                    log.info("  ... %d rows written so far", rows_written)
        del context

    log.info(
        "CSV written: %d open rows kept, %d expired rows dropped → %s",
        rows_written,
        rows_skipped,
        csv_path,
    )
    return rows_written


# ---------------------------------------------------------------------------
# Helper — build the output CSV filename
# ---------------------------------------------------------------------------

def build_csv_filename(zip_filename: str) -> str:
    """
    Derive the output CSV filename from the ZIP filename.

    'GrantsDBExtract20260416v2.zip'  →  '04_16_2026_grants_gov.csv'

    Falls back to today's date if the pattern doesn't match.
    """
    m = re.search(r"GrantsDBExtract(\d{4})(\d{2})(\d{2})", zip_filename)
    if m:
        year, month, day = m.group(1), m.group(2), m.group(3)
        return f"{month}_{day}_{year}_grants_gov.csv"

    log.warning(
        "Could not parse date from '%s'; using today's date for CSV name",
        zip_filename,
    )
    return datetime.now().strftime("%m_%d_%Y_grants_gov.csv")


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def main() -> None:
    log.info("=" * 60)
    log.info("Grants.gov XML Extractor")
    log.info("=" * 60)

    try:
        # 1. Discover the latest ZIP on the grants.gov page
        zip_url, zip_filename = get_latest_zip_url(PAGE_URL)

        # 2. Bail out early if we already processed this exact file
        if already_processed(zip_filename):
            log.info("Already processed '%s' — nothing to do.", zip_filename)
            log.info("Delete '%s' to force a fresh run.", STATE_FILE)
            return

        # 3. Download the ZIP (skip if it's already on disk from a previous
        #    partial run — the XML extract step will verify it's complete)
        zip_path = DOWNLOAD_DIR / zip_filename
        if zip_path.exists():
            log.info("ZIP already on disk: %s (skipping download)", zip_path)
        else:
            download_zip(zip_url, zip_path)

        # 4. Pull the XML out of the ZIP
        xml_path = extract_xml_from_zip(zip_path, DOWNLOAD_DIR)

        # 5. Convert XML → CSV
        csv_filename = build_csv_filename(zip_filename)
        csv_path = OUTPUT_DIR / csv_filename

        if csv_path.exists():
            log.info("Overwriting existing CSV: %s", csv_path)

        rows = xml_to_csv(xml_path, csv_path)

        # 6. Persist success state so re-runs skip this file
        mark_processed(zip_filename)

        log.info("=" * 60)
        log.info("SUCCESS")
        log.info("  Rows written : %d", rows)
        log.info("  Output file  : %s", csv_path)
        log.info("=" * 60)

    except KeyboardInterrupt:
        log.warning("Interrupted by user.")
        sys.exit(130)
    except RuntimeError as exc:
        log.error("ERROR: %s", exc)
        sys.exit(1)
    except requests.HTTPError as exc:
        log.error("HTTP error: %s", exc)
        sys.exit(1)
    except requests.ConnectionError:
        log.error("Connection error — check your internet connection.")
        sys.exit(1)
    except requests.Timeout:
        log.error("Request timed out — the server took too long to respond.")
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        log.error("Unexpected error: %s", exc, exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
