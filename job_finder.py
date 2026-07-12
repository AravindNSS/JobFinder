"""Interactively collect India job listings and export them to a CSV file."""

from __future__ import annotations

import csv
import math
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any, ContextManager
from urllib.parse import urlparse


SOURCES = ("naukri", "shine", "internshala")
CSV_FIELDS = (
    "role_name",
    "company",
    "yoe_expected",
    "direct_link",
    "job_source",
    "job_location",
)
FORMULA_PREFIXES = ("=", "+", "-", "@")
INTERNSHALA_PAGE_CAP = 100
_HIREHUNT_PATCH_LOCK = RLock()

_RANGE_PATTERN = re.compile(
    r"\b(?P<minimum>\d+(?:\.\d+)?)\s*(?:-|–|—|to)\s*"
    r"(?P<maximum>\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_PLUS_PATTERN = re.compile(
    r"\b(?P<minimum>\d+(?:\.\d+)?)\s*\+\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)
_EXACT_PATTERN = re.compile(
    r"\b(?P<minimum>\d+(?:\.\d+)?)\s*(?:years?|yrs?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExperienceRange:
    """A required experience interval; ``maximum=None`` represents an open range."""

    minimum: float
    maximum: float | None

    def display(self) -> str:
        if self.maximum is None:
            return f"{_format_number(self.minimum)}+ years"
        if self.minimum == self.maximum:
            return f"{_format_number(self.minimum)} years"
        return f"{_format_number(self.minimum)}-{_format_number(self.maximum)} years"


def _format_number(value: float) -> str:
    return str(int(value)) if value.is_integer() else str(value)


def parse_roles(raw_roles: str) -> list[str]:
    """Return distinct, non-empty comma-separated role names in input order."""

    roles: list[str] = []
    seen: set[str] = set()
    for item in raw_roles.split(","):
        role = item.strip()
        key = role.casefold()
        if role and key not in seen:
            roles.append(role)
            seen.add(key)
    return roles


def parse_non_negative_number(raw_value: str) -> float:
    """Parse an experience boundary and reject negative or non-numeric input."""

    try:
        value = float(raw_value.strip())
    except ValueError as error:
        raise ValueError("Enter a non-negative number.") from error
    if not math.isfinite(value) or value < 0:
        raise ValueError("Enter a non-negative number.")
    return value


def _coerce_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _mapping_value(value: Mapping[str, Any], names: Iterable[str]) -> Any:
    lowered = {str(key).casefold(): item for key, item in value.items()}
    for name in names:
        if name.casefold() in lowered:
            return lowered[name.casefold()]
    return None


def extract_experience(value: Any) -> ExperienceRange | None:
    """Extract common numeric experience representations from source job data."""

    if isinstance(value, ExperienceRange):
        return value
    if isinstance(value, Mapping):
        minimum = _coerce_number(_mapping_value(value, ("min", "minimum", "min_experience")))
        maximum = _coerce_number(_mapping_value(value, ("max", "maximum", "max_experience")))
        if minimum is not None and (maximum is None or maximum >= minimum):
            return ExperienceRange(minimum, maximum)
        return None
    if isinstance(value, (tuple, list)) and len(value) == 2:
        minimum, maximum = (_coerce_number(item) for item in value)
        if minimum is not None and maximum is not None and maximum >= minimum:
            return ExperienceRange(minimum, maximum)

    text = str(value or "")
    for pattern, open_ended in ((_RANGE_PATTERN, False), (_PLUS_PATTERN, True), (_EXACT_PATTERN, False)):
        match = pattern.search(text)
        if match is None:
            continue
        minimum = float(match.group("minimum"))
        maximum = None if open_ended else float(match.groupdict().get("maximum") or minimum)
        return ExperienceRange(minimum, maximum)
    return None


def overlaps_requested_range(experience: ExperienceRange, minimum: float, maximum: float) -> bool:
    """Return whether a job interval overlaps the requested inclusive interval."""

    return experience.minimum <= maximum and (experience.maximum is None or experience.maximum >= minimum)


def _job_value(job: Any, names: Iterable[str]) -> Any:
    if isinstance(job, Mapping):
        return _mapping_value(job, names)
    for name in names:
        value = getattr(job, name, None)
        if value not in (None, ""):
            return value
    return None


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, Mapping):
        preferred = _mapping_value(value, ("display_name", "name", "label", "value", "city"))
        return _as_text(preferred) if preferred is not None else ""
    return str(value).strip()


def normalise_job(job: Any, searched_role: str, requested_location: str) -> dict[str, str]:
    """Map HireHunt's normalized model or mapping into the CSV schema."""

    source_title = _as_text(_job_value(job, ("title", "job_title", "role")))
    source_company = _as_text(_job_value(job, ("company", "company_name", "employer")))
    source_location = _as_text(_job_value(job, ("location", "job_location", "city")))
    title = source_title or searched_role
    company = source_company or "Unknown"
    source = _as_text(_job_value(job, ("source", "site_name", "job_source"))) or "Unknown"
    location = source_location or requested_location
    # HireHunt exposes both a job detail URL and (when available) the final application URL.
    direct_link = _as_text(_job_value(job, ("apply_url", "job_url", "url", "direct_link", "link")))

    # Prefer HireHunt's structured bounds, then a source field, then the description.
    experience_minimum = _coerce_number(_job_value(job, ("experience_min",)))
    experience_maximum = _coerce_number(_job_value(job, ("experience_max",)))
    experience = None
    if experience_minimum is not None:
        if experience_maximum is None or experience_maximum >= experience_minimum:
            experience = ExperienceRange(experience_minimum, experience_maximum)
    elif experience_maximum is not None:
        # HireHunt represents "up to N years" with only experience_max populated.
        experience = ExperienceRange(0, experience_maximum)
    if experience is None:
        experience = extract_experience(
            _job_value(
                job,
                ("experience_text", "experience", "experience_range", "years_of_experience", "yoe"),
            )
        )
    if experience is None:
        experience = extract_experience(_job_value(job, ("description", "job_description")))

    return {
        "role_name": title,
        "company": company,
        "yoe_expected": experience.display() if experience else "Unknown",
        "direct_link": direct_link,
        "job_source": source,
        "job_location": location,
        # Fallback deduplication is safe only when the board supplied every identity field.
        "_fallback_identity_valid": bool(source_title and source_company and source_location),
    }


def _record_experience(record: Mapping[str, str]) -> ExperienceRange | None:
    return extract_experience(record.get("yoe_expected"))


def filter_by_experience(
    records: Iterable[dict[str, str]], minimum: float, maximum: float
) -> list[dict[str, str]]:
    """Keep Unknown YOE entries and records whose reported interval overlaps the request."""

    kept: list[dict[str, str]] = []
    for record in records:
        experience = _record_experience(record)
        if experience is None or overlaps_requested_range(experience, minimum, maximum):
            kept.append(record)
    return kept


def _normalise_key(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip().casefold())


def _quality(record: Mapping[str, str]) -> tuple[int, int, int, int]:
    """Prefer records with an application link, known YOE, source, and location."""

    return (
        int(bool(record["direct_link"])),
        int(record["yoe_expected"] != "Unknown"),
        int(record["job_source"] != "Unknown"),
        int(bool(record["job_location"])),
    )


def _fallback_identity(record: Mapping[str, Any]) -> tuple[str, str, str, str] | None:
    """Return a safe source-provided identity, or None when data was synthesized."""

    if not record.get("_fallback_identity_valid", True):
        return None
    fields = ("role_name", "company", "job_location", "job_source")
    values = tuple(_normalise_key(str(record.get(field, ""))) for field in fields)
    if not all(values) or "unknown" in values:
        return None
    return values


def deduplicate_records(records: Iterable[dict[str, str]]) -> tuple[list[dict[str, str]], int]:
    """Merge URL or safe fallback-identity duplicates in near-linear time."""

    record_list = list(records)
    parents = list(range(len(record_list)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parents[right_root] = left_root

    url_indices: dict[str, int] = {}
    identity_indices: dict[tuple[str, str, str, str], int] = {}
    for index, record in enumerate(record_list):
        url = _normalise_key(record["direct_link"])
        # A direct URL is a stronger identity; only URL-less records use the fallback key.
        identity = _fallback_identity(record) if not url else None
        if url:
            if url in url_indices:
                union(index, url_indices[url])
            else:
                url_indices[url] = index
        if identity is not None:
            if identity in identity_indices:
                union(index, identity_indices[identity])
            else:
                identity_indices[identity] = index

    groups: dict[int, list[int]] = {}
    for index in range(len(record_list)):
        groups.setdefault(find(index), []).append(index)

    selected: list[tuple[int, dict[str, str]]] = []
    duplicates = 0
    for indices in groups.values():
        duplicates += len(indices) - 1
        best_index = max(indices, key=lambda index: (_quality(record_list[index]), -index))
        selected.append((min(indices), record_list[best_index]))
    selected.sort(key=lambda item: item[0])
    return [record for _, record in selected], duplicates


def _get_scrape_jobs() -> Callable[..., Any]:
    try:
        from hirehunt import scrape_jobs
    except ImportError as error:
        raise RuntimeError(
            "HireHunt is not installed. Activate .venv and run: pip install -r requirements.txt"
        ) from error
    return scrape_jobs


def _result_jobs(result: Any) -> Iterable[Any]:
    return result.get("jobs", []) if isinstance(result, Mapping) else getattr(result, "jobs", [])


def _result_errors(result: Any) -> Any:
    return result.get("errors", []) if isinstance(result, Mapping) else getattr(result, "errors", [])


def _result_value(result: Any, name: str, default: Any) -> Any:
    return result.get(name, default) if isinstance(result, Mapping) else getattr(result, name, default)


def _format_source_errors(errors: Any, role: str) -> list[str]:
    if not errors:
        return []
    if isinstance(errors, Mapping):
        return [f"{role} / {source}: {message}" for source, message in errors.items()]
    if isinstance(errors, (str, bytes)):
        return [f"{role}: {errors}"]
    return [f"{role}: {error}" for error in errors]


def _format_result_diagnostics(result: Any, role: str) -> list[str]:
    """Expose HireHunt warnings, partial status, and failed source completion details."""

    diagnostics = [f"{role}: {warning}" for warning in _result_value(result, "warnings", [])]
    if _result_value(result, "partial", False):
        diagnostics.append(f"{role}: HireHunt returned partial results.")
    stats = _result_value(result, "stats", {})
    if not isinstance(stats, Mapping):
        return diagnostics
    for source, stat in stats.items():
        errors = _result_value(stat, "errors", 0)
        completion = str(_result_value(stat, "completion", "unknown"))
        reason = str(_result_value(stat, "completion_reason", "")).strip()
        if errors or "failed" in completion.casefold() or "partial" in completion.casefold():
            detail = f"{role} / {source}: completion={completion}"
            diagnostics.append(f"{detail}; {reason}" if reason else detail)
    return diagnostics


def _source_for_url(url: str) -> str:
    host = urlparse(url).netloc.casefold()
    for source in SOURCES:
        if source in host:
            return source
    return "unknown source"


class RequestMonitorDiagnostics(list[str]):
    """Captured request failures and successful page counts from one HireHunt run."""

    def __init__(self) -> None:
        super().__init__()
        self.successful_requests: dict[str, int] = {}

    def record_success(self, source: str) -> None:
        self.successful_requests[source] = self.successful_requests.get(source, 0) + 1


@contextmanager
def _monitor_hirehunt_requests() -> Iterable[RequestMonitorDiagnostics]:
    """Capture job-board request failures that HireHunt 0.5.0 otherwise swallows."""

    # HireHunt stores safe_get references in module globals. Serialize the entire patch lifecycle
    # so concurrent interactive runs cannot wrap or restore one another's request functions.
    with _HIREHUNT_PATCH_LOCK:
        from hirehunt.scrapers import naukri
        from hirehunt.utils import fetchers

        diagnostics = RequestMonitorDiagnostics()
        original_naukri_safe_get = naukri.safe_get
        original_fetcher_safe_get = fetchers.safe_get

        def observed_safe_get(original: Callable[..., Any]) -> Callable[..., Any]:
            def wrapped(*args: Any, **kwargs: Any) -> Any:
                url = str(kwargs.get("url") or (args[1] if len(args) > 1 else ""))
                source = _source_for_url(url)
                response = original(*args, **kwargs)
                if response is None:
                    diagnostics.append(f"{source}: request failed after retries ({url})")
                elif response.status_code != 200:
                    diagnostics.append(f"{source}: HTTP {response.status_code} while fetching {url}")
                else:
                    diagnostics.record_success(source)
                return response

            return wrapped

        naukri.safe_get = observed_safe_get(original_naukri_safe_get)
        fetchers.safe_get = observed_safe_get(original_fetcher_safe_get)
        try:
            yield diagnostics
        finally:
            naukri.safe_get = original_naukri_safe_get
            fetchers.safe_get = original_fetcher_safe_get


def collect_jobs(
    roles: Iterable[str],
    location: str,
    minimum_yoe: float,
    maximum_yoe: float,
    scraper: Callable[..., Any] | None = None,
    request_monitor_factory: Callable[[], ContextManager[list[str]]] | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """Collect and YOE-filter exhaustive role results despite individual source failures."""

    scraper = scraper or _get_scrape_jobs()
    request_monitor_factory = request_monitor_factory or _monitor_hirehunt_requests
    records: list[dict[str, str]] = []
    failures: list[str] = []
    city_filter = "" if location.casefold() == "india" else location
    for role in roles:
        try:
            with request_monitor_factory() as request_failures:
                result = scraper(
                    search_term=role,
                    sources=list(SOURCES),
                    city=city_filter,
                    country="India",
                    # HireHunt only filters by the listing's minimum YOE against this upper bound.
                    # The overlap-aware lower-bound check follows during normalization.
                    experience_max=maximum_yoe,
                    results_wanted=0,
                )
        except Exception as error:  # A network or parser failure must not stop later roles.
            failures.append(f"{role}: {error}")
            continue
        records.extend(
            record
            for job in _result_jobs(result)
            if (record := normalise_job(job, role, location))
            in filter_by_experience([record], minimum_yoe, maximum_yoe)
        )
        failures.extend(_format_source_errors(_result_errors(result), role))
        failures.extend(_format_result_diagnostics(result, role))
        failures.extend(f"{role} / {failure}" for failure in request_failures)
        if (
            isinstance(request_failures, RequestMonitorDiagnostics)
            and request_failures.successful_requests.get("internshala", 0) >= INTERNSHALA_PAGE_CAP
        ):
            failures.append(
                f"{role} / internshala: reached HireHunt's {INTERNSHALA_PAGE_CAP}-page cap; "
                "results may be incomplete."
            )
    return records, failures


def _escape_csv_value(value: Any) -> str:
    """Prevent spreadsheet programs from evaluating untrusted CSV cells as formulas."""

    text = "" if value is None else str(value)
    return f"'{text}" if text.lstrip(" \t\r\n").startswith(FORMULA_PREFIXES) else text


def write_csv(records: Iterable[Mapping[str, str]], output_path: Path | None = None) -> Path:
    """Write the fixed CSV schema and return the absolute output path."""

    if output_path is None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_path = Path(__file__).resolve().parent / f"jobs_{timestamp}.csv"
    with output_path.open("w", newline="", encoding="utf-8-sig") as output_file:
        writer = csv.DictWriter(output_file, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(
            {field: _escape_csv_value(record.get(field, "")) for field in CSV_FIELDS}
            for record in records
        )
    return output_path.resolve()


def _prompt_roles() -> list[str]:
    while True:
        roles = parse_roles(input("Role name(s), separated by commas: "))
        if roles:
            return roles
        print("Enter at least one role name.")


def _prompt_experience_boundary(prompt: str) -> float:
    while True:
        try:
            return parse_non_negative_number(input(prompt))
        except ValueError as error:
            print(error)


def _prompt_location() -> str:
    while True:
        location = input("Location (for nationwide results, enter India): ").strip()
        if location:
            return location
        print("Enter a location.")


def main() -> int:
    print("India Job Finder — searches Naukri, Shine, and Internshala.")
    roles = _prompt_roles()
    minimum = _prompt_experience_boundary("Minimum YOE: ")
    maximum = _prompt_experience_boundary("Maximum YOE: ")
    while maximum < minimum:
        print("Maximum YOE must be greater than or equal to minimum YOE.")
        maximum = _prompt_experience_boundary("Maximum YOE: ")
    location = _prompt_location()

    print("Searching job boards. This can take a few minutes...")
    try:
        collected, failures = collect_jobs(roles, location, minimum, maximum)
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1

    unique, duplicates = deduplicate_records(collected)
    output_path = write_csv(unique)

    print(f"CSV written: {output_path}")
    print(f"Rows written: {len(unique)}")
    print(f"Duplicates removed: {duplicates}")
    if failures:
        print("Source failures (successful results were still exported):")
        for failure in failures:
            print(f"- {failure}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
