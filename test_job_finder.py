import csv
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

import job_finder


class JobFinderTests(unittest.TestCase):
    def test_parse_roles_trims_and_removes_case_insensitive_duplicates(self):
        self.assertEqual(
            job_finder.parse_roles(" Python Developer, data analyst, python developer, "),
            ["Python Developer", "data analyst"],
        )

    def test_parse_non_negative_number_rejects_invalid_values(self):
        self.assertEqual(job_finder.parse_non_negative_number("2.5"), 2.5)
        for invalid_value in ("-1", "two", "nan", "inf", "Infinity"):
            with self.subTest(invalid_value=invalid_value), self.assertRaises(ValueError):
                job_finder.parse_non_negative_number(invalid_value)

    def test_extract_experience_supports_ranges_plus_and_exact_values(self):
        self.assertEqual(job_finder.extract_experience("2-5 years"), job_finder.ExperienceRange(2, 5))
        self.assertEqual(job_finder.extract_experience("3 to 6 yrs"), job_finder.ExperienceRange(3, 6))
        self.assertEqual(job_finder.extract_experience("4+ years"), job_finder.ExperienceRange(4, None))
        self.assertEqual(job_finder.extract_experience("1 year experience"), job_finder.ExperienceRange(1, 1))

    def test_overlap_and_unknown_experience_filtering(self):
        records = [
            {"yoe_expected": "2-5 years"},
            {"yoe_expected": "7 years"},
            {"yoe_expected": "Unknown"},
        ]
        self.assertEqual(len(job_finder.filter_by_experience(records, 3, 4)), 2)

    def test_deduplication_prefers_record_with_a_direct_link(self):
        incomplete = {
            "role_name": "Data Engineer",
            "company": "Acme",
            "yoe_expected": "Unknown",
            "direct_link": "https://example.com/jobs/1",
            "job_source": "naukri",
            "job_location": "Bengaluru",
        }
        complete = {**incomplete, "yoe_expected": "3 years"}
        records, duplicate_count = job_finder.deduplicate_records([incomplete, complete])
        self.assertEqual(duplicate_count, 1)
        self.assertEqual(records, [complete])

    def test_deduplication_keeps_incomplete_records_distinct(self):
        first = {
            "role_name": "Developer",
            "company": "Unknown",
            "yoe_expected": "Unknown",
            "direct_link": "",
            "job_source": "naukri",
            "job_location": "India",
            "_fallback_identity_valid": False,
        }
        second = {**first, "job_source": "shine"}
        records, duplicate_count = job_finder.deduplicate_records([first, second])
        self.assertEqual(duplicate_count, 0)
        self.assertEqual(records, [first, second])

    def test_deduplication_keeps_distinct_url_less_records_from_different_sources(self):
        base = {
            "role_name": "Developer",
            "company": "Acme",
            "yoe_expected": "3 years",
            "direct_link": "",
            "job_location": "Pune",
            "_fallback_identity_valid": True,
        }
        records, duplicate_count = job_finder.deduplicate_records(
            [{**base, "job_source": "naukri"}, {**base, "job_source": "shine"}]
        )
        self.assertEqual(duplicate_count, 0)
        self.assertEqual(len(records), 2)

    def test_deduplication_keeps_same_identity_records_with_different_urls(self):
        base = {
            "role_name": "Developer",
            "company": "Acme",
            "yoe_expected": "3 years",
            "job_source": "naukri",
            "job_location": "Pune",
            "_fallback_identity_valid": True,
        }
        records, duplicate_count = job_finder.deduplicate_records(
            [{**base, "direct_link": "https://example.com/jobs/1"}, {**base, "direct_link": "https://example.com/jobs/2"}]
        )
        self.assertEqual(duplicate_count, 0)
        self.assertEqual(len(records), 2)

    def test_deduplication_uses_a_bounded_number_of_key_normalisations(self):
        records = [
            {
                "role_name": f"Developer {index}",
                "company": "Acme",
                "yoe_expected": "Unknown",
                "direct_link": f"https://example.com/{index}",
                "job_source": "naukri",
                "job_location": "Pune",
            }
            for index in range(200)
        ]
        with patch("job_finder._normalise_key", wraps=job_finder._normalise_key) as normalise_key:
            unique, duplicate_count = job_finder.deduplicate_records(records)
        self.assertEqual(len(unique), 200)
        self.assertEqual(duplicate_count, 0)
        self.assertLessEqual(normalise_key.call_count, 1_000)

    def test_write_csv_has_the_fixed_column_order(self):
        record = dict(zip(job_finder.CSV_FIELDS, ("Developer", "Acme", "Unknown", "url", "naukri", "Pune")))
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = job_finder.write_csv([record], Path(temporary_directory) / "jobs.csv")
            with path.open(newline="", encoding="utf-8-sig") as output_file:
                rows = list(csv.reader(output_file))
        self.assertEqual(rows[0], list(job_finder.CSV_FIELDS))
        self.assertEqual(rows[1], [record[column] for column in job_finder.CSV_FIELDS])

    def test_write_csv_neutralises_spreadsheet_formula_cells(self):
        record = dict(zip(job_finder.CSV_FIELDS, ("=HYPERLINK(\"x\")", "+Acme", "-1", "@url", "shine", "Pune")))
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = job_finder.write_csv([record], Path(temporary_directory) / "jobs.csv")
            with path.open(newline="", encoding="utf-8-sig") as output_file:
                row = next(csv.DictReader(output_file))
        self.assertEqual(row["role_name"], "'=HYPERLINK(\"x\")")
        self.assertEqual(row["company"], "'+Acme")
        self.assertEqual(row["yoe_expected"], "'-1")
        self.assertEqual(row["direct_link"], "'@url")

    def test_write_csv_neutralises_whitespace_prefixed_spreadsheet_formulas(self):
        record = dict(zip(job_finder.CSV_FIELDS, ("\t=HYPERLINK(\"x\")", " =1+1", "Unknown", "url", "shine", "Pune")))
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = job_finder.write_csv([record], Path(temporary_directory) / "jobs.csv")
            with path.open(newline="", encoding="utf-8-sig") as output_file:
                row = next(csv.DictReader(output_file))
        self.assertEqual(row["role_name"], "'\t=HYPERLINK(\"x\")")
        self.assertEqual(row["company"], "' =1+1")

    def test_collect_jobs_preserves_results_when_a_source_reports_an_error(self):
        def fake_scraper(**kwargs):
            self.assertEqual(kwargs["sources"], list(job_finder.SOURCES))
            self.assertEqual(kwargs["city"], "Bengaluru")
            self.assertEqual(kwargs["experience_max"], 4)
            self.assertEqual(kwargs["results_wanted"], 0)
            return SimpleNamespace(
                jobs=[
                    {
                        "title": "Backend Developer",
                        "company": "Acme",
                        "experience": "2-4 years",
                        "url": "https://example.com/apply",
                        "source": "naukri",
                        "location": "Bengaluru",
                    }
                ],
                errors={"shine": "rate limited"},
            )

        records, failures = job_finder.collect_jobs(
            ["Backend Developer"], "Bengaluru", 2, 4, fake_scraper
        )
        self.assertEqual(records[0]["direct_link"], "https://example.com/apply")
        self.assertEqual(records[0]["job_source"], "naukri")
        self.assertEqual(records[0]["job_location"], "Bengaluru")
        self.assertEqual(failures, ["Backend Developer / shine: rate limited"])

    def test_collect_jobs_uses_no_city_filter_for_india(self):
        def fake_scraper(**kwargs):
            self.assertEqual(kwargs["city"], "")
            return SimpleNamespace(jobs=[], errors={})

        records, failures = job_finder.collect_jobs(["Developer"], "India", 1, 3, fake_scraper)
        self.assertEqual(records, [])
        self.assertEqual(failures, [])

    def test_collect_jobs_surfaces_hirehunt_warnings_partial_status_and_source_stats(self):
        def fake_scraper(**kwargs):
            return SimpleNamespace(
                jobs=[],
                errors={},
                warnings=["shine: returned 0 results for 'Developer'"],
                partial=True,
                stats={
                    "shine": SimpleNamespace(
                        errors=1,
                        completion="failed",
                        completion_reason="request timeout",
                    )
                },
            )

        _, failures = job_finder.collect_jobs(["Developer"], "Pune", 1, 3, fake_scraper)
        self.assertIn("Developer: shine: returned 0 results for 'Developer'", failures)
        self.assertIn("Developer: HireHunt returned partial results.", failures)
        self.assertIn("Developer / shine: completion=failed; request timeout", failures)

    def test_collect_jobs_surfaces_a_silent_adapter_request_failure_after_results(self):
        @contextmanager
        def request_monitor():
            yield ["shine: HTTP 503 while fetching https://www.shine.com/jobs?page=2"]

        def fake_scraper(**kwargs):
            return SimpleNamespace(
                jobs=[
                    {
                        "title": "Developer",
                        "company": "Acme",
                        "experience": "2 years",
                        "source": "shine",
                        "location": "Pune",
                    }
                ],
                errors={},
                warnings=[],
                partial=False,
                stats={},
            )

        records, failures = job_finder.collect_jobs(
            ["Developer"], "Pune", 1, 3, fake_scraper, request_monitor
        )
        self.assertEqual(len(records), 1)
        self.assertIn(
            "Developer / shine: HTTP 503 while fetching https://www.shine.com/jobs?page=2",
            failures,
        )

    def test_collect_jobs_reports_the_internshala_page_cap(self):
        @contextmanager
        def request_monitor():
            diagnostics = job_finder.RequestMonitorDiagnostics()
            diagnostics.successful_requests["internshala"] = job_finder.INTERNSHALA_PAGE_CAP
            yield diagnostics

        def fake_scraper(**kwargs):
            return SimpleNamespace(jobs=[], errors={}, warnings=[], partial=False, stats={})

        _, failures = job_finder.collect_jobs(
            ["Developer"], "Pune", 1, 3, fake_scraper, request_monitor
        )
        self.assertIn(
            "Developer / internshala: reached HireHunt's 100-page cap; results may be incomplete.",
            failures,
        )

    def test_request_monitor_records_non_200_hirehunt_adapter_responses(self):
        from hirehunt.scrapers import naukri

        def non_200_response(*args, **kwargs):
            return SimpleNamespace(status_code=503)

        with patch.object(naukri, "safe_get", non_200_response):
            with job_finder._monitor_hirehunt_requests() as failures:
                response = naukri.safe_get(object(), "https://www.naukri.com/jobapi/v2/search")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            failures,
            ["naukri: HTTP 503 while fetching https://www.naukri.com/jobapi/v2/search"],
        )

    def test_request_monitor_serializes_overlapping_contexts(self):
        first_entered = Event()
        release_first = Event()
        second_entered = Event()

        def first_run():
            with job_finder._monitor_hirehunt_requests():
                first_entered.set()
                release_first.wait(timeout=2)

        def second_run():
            with job_finder._monitor_hirehunt_requests():
                second_entered.set()

        first_thread = Thread(target=first_run)
        second_thread = Thread(target=second_run)
        first_thread.start()
        self.assertTrue(first_entered.wait(timeout=1))
        second_thread.start()
        self.assertFalse(second_entered.wait(timeout=0.1))
        release_first.set()
        first_thread.join(timeout=2)
        second_thread.join(timeout=2)
        self.assertFalse(first_thread.is_alive())
        self.assertFalse(second_thread.is_alive())
        self.assertTrue(second_entered.is_set())

    def test_collect_jobs_does_not_drop_match_after_the_first_fifty_results(self):
        nonmatching = {
            "title": "Developer",
            "company": "Acme",
            "experience": "8 years",
            "source": "naukri",
            "location": "Pune",
        }
        matching = {**nonmatching, "experience": "3-4 years", "job_url": "https://example.com/51"}

        def fake_scraper(**kwargs):
            self.assertEqual(kwargs["results_wanted"], 0)
            return SimpleNamespace(jobs=[nonmatching] * 50 + [matching], errors={})

        records, _ = job_finder.collect_jobs(["Developer"], "Pune", 3, 4, fake_scraper)
        self.assertEqual(records, [job_finder.normalise_job(matching, "Developer", "Pune")])

    def test_normalise_job_prefers_structured_yoe_and_apply_url(self):
        record = job_finder.normalise_job(
            {
                "title": "Platform Engineer",
                "company": "Acme",
                "experience_min": 3,
                "experience_max": 5,
                "job_url": "https://board.example/jobs/1",
                "apply_url": "https://company.example/apply/1",
            },
            "Platform Engineer",
            "Hyderabad",
        )
        self.assertEqual(record["yoe_expected"], "3-5 years")
        self.assertEqual(record["direct_link"], "https://company.example/apply/1")

    def test_normalise_job_handles_max_only_and_non_finite_experience(self):
        max_only = job_finder.normalise_job(
            {"title": "Developer", "experience_max": 2}, "Developer", "Pune"
        )
        invalid = job_finder.normalise_job(
            {"title": "Developer", "experience_min": "nan", "experience_max": "inf"},
            "Developer",
            "Pune",
        )
        self.assertEqual(max_only["yoe_expected"], "0-2 years")
        self.assertEqual(invalid["yoe_expected"], "Unknown")
        self.assertEqual(job_finder.filter_by_experience([max_only], 3, 4), [])


if __name__ == "__main__":
    unittest.main()
