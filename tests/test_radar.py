import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import radar  # noqa: E402


SAMPLE_CONFIG = {
    "exclude_companies": ["excludedco"],
    "min_salary_usd": 55000,
    "role_include": [
        r"support manager",
        r"support operations",
        r"product support",
        r"customer support lead",
        r"ai support",
        r"training and enablement",
    ],
    "role_exclude": [
        r"\bit support\b",
        r"sales ops",
        r"software engineer",
    ],
    "remote_regions": [
        r"\bbrazil\b",
        r"\blatam\b",
        r"latin america",
        r"\bglobal\b",
        r"\bworldwide\b",
        r"\bamer\b",
    ],
    "remote_exclude_locations": [
        r"united states",
        r"\bus only\b",
        r"remote - us",
    ],
    "relocation_hubs": [
        r"london",
        r"dublin",
        r"berlin",
        r"paris",
        r"san francisco",
    ],
    "relocation_require_explicit_sponsorship": False,
}


class TestRadar(unittest.TestCase):
    def test_strip_html_preserves_breaks(self):
        raw = "<p>Hello &amp; welcome</p><ul><li>One</li><li>Two</li></ul>"
        self.assertEqual(radar.strip_html(raw), "Hello & welcome\nOne\nTwo")

    def test_track_a_remote_global_and_rejects_us_only(self):
        ok_job = radar.JobRecord(
            id="ashby:supabase:1",
            company="supabase",
            ats="ashby",
            title="Support Manager",
            location="Remote, AMER",
            is_remote=True,
            workplace_type="Remote",
            department="Support",
            url="https://example.com/1",
            compensation_text="Equity / ESOP",
            max_salary_usd=None,
            has_equity=True,
            visa_signal="unknown",
            track="",
            description_plain="We offer ESOP equity worldwide.",
        )
        res = radar.classify_job(ok_job, SAMPLE_CONFIG)
        self.assertIsNotNone(res)
        self.assertEqual(res.track, "remote")

        us_only = radar.JobRecord(
            id="ashby:acme:2",
            company="acme",
            ats="ashby",
            title="Support Manager",
            location="Remote, United States",
            is_remote=True,
            workplace_type="Remote",
            department="Support",
            url="https://example.com/2",
            compensation_text="$120K",
            max_salary_usd=120000,
            has_equity=False,
            visa_signal="unknown",
            track="",
            description_plain="US only role.",
        )
        self.assertIsNone(radar.classify_job(us_only, SAMPLE_CONFIG))

    def test_track_b_relocation_and_rejects_no_sponsorship(self):
        berlin = radar.JobRecord(
            id="ashby:n8n:1",
            company="n8n",
            ats="ashby",
            title="Support Operations Lead",
            location="Berlin, Germany",
            is_remote=False,
            workplace_type="Hybrid",
            department="Operations",
            url="https://example.com/3",
            compensation_text="€80K – €100K",
            max_salary_usd=None,
            has_equity=True,
            visa_signal="unknown",
            track="",
            description_plain="We can sponsor visas to Germany for qualified candidates.",
        )
        res = radar.classify_job(berlin, SAMPLE_CONFIG)
        self.assertIsNotNone(res)
        self.assertEqual(res.track, "relocation")
        self.assertEqual(res.visa_signal, "sponsored")

        no_visa = radar.JobRecord(
            id="gh:acme:4",
            company="acme",
            ats="greenhouse",
            title="Product Support Manager",
            location="London, UK",
            is_remote=False,
            workplace_type="Hybrid",
            department="Support",
            url="https://example.com/4",
            compensation_text="",
            max_salary_usd=None,
            has_equity=False,
            visa_signal="unknown",
            track="",
            description_plain="Unfortunately we are unable to sponsor visas for this position.",
        )
        self.assertIsNone(radar.classify_job(no_visa, SAMPLE_CONFIG))

    def test_salary_floor_and_company_exclusion(self):
        low_pay = radar.JobRecord(
            id="gh:acme:5",
            company="acme",
            ats="greenhouse",
            title="Product Support Specialist",
            location="Remote, LATAM",
            is_remote=True,
            workplace_type="Remote",
            department="Support",
            url="https://example.com/5",
            compensation_text="$30,000 - $38,000",
            max_salary_usd=38000,
            has_equity=False,
            visa_signal="unknown",
            track="",
            description_plain="Annual salary $30,000 - $38,000 USD.",
        )
        self.assertIsNone(radar.classify_job(low_pay, SAMPLE_CONFIG))

        excluded = radar.JobRecord(
            id="ashby:excludedco:6",
            company="excludedco",
            ats="ashby",
            title="Support Manager",
            location="Remote, Global",
            is_remote=True,
            workplace_type="Remote",
            department="Support",
            url="https://example.com/6",
            compensation_text="$90,000",
            max_salary_usd=90000,
            has_equity=True,
            visa_signal="unknown",
            track="",
            description_plain="Global role.",
        )
        self.assertIsNone(radar.classify_job(excluded, SAMPLE_CONFIG))

    def test_diff_seen_reports_only_new_jobs(self):
        job = radar.JobRecord(
            id="ashby:supabase:1",
            company="supabase",
            ats="ashby",
            title="Support Manager",
            location="Remote, AMER",
            is_remote=True,
            workplace_type="Remote",
            department="Support",
            url="https://example.com/1",
            compensation_text="ESOP",
            max_salary_usd=None,
            has_equity=True,
            visa_signal="unknown",
            track="remote",
            description_plain="ESOP",
        )
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "seen.json"
            first_new, first_state = radar.diff_seen([job], state)
            self.assertEqual(len(first_new), 1)
            state.write_text(json.dumps(first_state), encoding="utf-8")

            second_new, _ = radar.diff_seen([job], state)
            self.assertEqual(len(second_new), 0)

    def test_extract_compensation(self):
        summary, max_usd, has_eq = radar.extract_compensation(
            "$95K – $135K • Offers Equity",
            "Join a startup with $500M Series F funding.",
        )
        self.assertEqual(max_usd, 135000)
        self.assertTrue(has_eq)
        self.assertIn("$95K", summary)


if __name__ == "__main__":
    unittest.main()
