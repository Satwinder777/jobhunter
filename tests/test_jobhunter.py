import contextlib, io, json, os, re, subprocess, sys, shutil, tempfile, unittest
from argparse import Namespace
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import jobhunter as jh

def run(*a, root=ROOT):
    return subprocess.run([sys.executable, str(root / "jobhunter.py"), *a],
                          capture_output=True, text=True, cwd=root)

class T(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="flutter_job_hunter_test_")
        self.root = Path(self.temp_dir.name) / "project"
        shutil.copytree(
            ROOT,
            self.root,
            ignore=shutil.ignore_patterns(
                ".git", "__pycache__", "data", "applications", "tracker.csv", "dashboard.html"
            ),
        )
        (self.root / "data").mkdir()
        self.run = lambda *args: run(*args, root=self.root)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_salary_parse(self):
        self.assertEqual(jh.parse_salary_lpa("₹10,00,000 - ₹14,00,000 a year"), (10.0, 14.0))
        self.assertEqual(jh.parse_salary_lpa("8-14 LPA"), (8.0, 14.0))
        self.assertIsNone(jh.parse_salary_lpa("$120,000"))
        self.assertIsNone(jh.parse_salary_lpa("Not disclosed"))

    def test_apify_input_templates(self):
        cfg = json.loads((self.root / "config.json").read_text(encoding="utf-8"))
        google = jh.build_apify_inputs(cfg, "google-jobs", 20)
        self.assertEqual(google[0]["input"]["countryCode"], "in")
        self.assertEqual(google[0]["input"]["datePosted"], "week")
        self.assertEqual(google[0]["input"]["maxItems"], 50)  # Actor schema minimum
        self.assertEqual(google[0]["max_items"], 20)  # Apify run-level billable cap
        self.assertEqual(google[0]["input"]["queries"], cfg["search"]["queries"])

        wellfound = jh.build_apify_inputs(cfg, "wellfound", 20)
        self.assertEqual(sum(run["max_items"] for run in wellfound), 20)
        self.assertTrue(all(run["input"]["maxJobs"] == run["max_items"] for run in wellfound))
        self.assertTrue(all("postedWithinDays" not in run["input"] for run in wellfound))
        self.assertFalse(cfg["apify"]["sources"]["wellfound"]["supports_posted_filter"])
        self.assertFalse(cfg["apify"]["sources"]["linkedin"]["enabled"])
        with self.assertRaisesRegex(ValueError, "is disabled"):
            jh.build_apify_inputs(cfg, "linkedin", 20)

    def test_fetch_is_dry_run_without_yes_and_requires_token(self):
        cfg_path = jh.CONFIG_PATH
        with patch.object(jh, "CONFIG_PATH", self.root / "config.json"):
            with patch("jobhunter.apify_api_request", side_effect=AssertionError("network call")):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    jh.cmd_fetch(Namespace(source="google-jobs", limit=20, yes=False))
                self.assertIn("DRY RUN", output.getvalue())
                self.assertIn('"countryCode": "in"', output.getvalue())
                self.assertNotIn("APIFY_TOKEN", output.getvalue())

            with patch.dict(os.environ, {"APIFY_TOKEN": ""}):
                with self.assertRaisesRegex(SystemExit, "APIFY_TOKEN is missing"):
                    jh.cmd_fetch(Namespace(source="google-jobs", limit=20, yes=True))

            with patch.dict(os.environ, {"APIFY_TOKEN": "test-token"}):
                with patch("jobhunter.apify_api_request", side_effect=AssertionError("network call")):
                    with self.assertRaisesRegex(SystemExit, "no Actor-side 7-day posting filter"):
                        jh.cmd_fetch(Namespace(source="wellfound", limit=5, yes=True))
        self.assertEqual(jh.CONFIG_PATH, cfg_path)

    def test_actor_start_502_warns_run_may_have_started_without_retrying(self):
        error = HTTPError("https://api.apify.com/v2/acts/example~actor/runs", 502,
                          "Bad Gateway", hdrs=None, fp=None)
        with patch.object(jh, "urlopen", side_effect=error) as mocked:
            with self.assertRaisesRegex(RuntimeError, "may still have started") as raised:
                jh.apify_api_request("POST", "/v2/acts/example~actor/runs?maxItems=12",
                                     "secret-test-token", body={})
        self.assertIn("Apify Console > Runs before retrying", str(raised.exception))
        self.assertNotIn("secret-test-token", str(raised.exception))
        self.assertEqual(mocked.call_count, 1)

    def test_fetch_uses_mocked_apify_http_and_ingests_results(self):
        requests = []
        today = jh.date.today().isoformat()
        dataset_items = [{
            "jobId": "real-job-1",
            "title": "Flutter Developer",
            "companyName": "RealCo",
            "location": "Bengaluru, India",
            "applyUrl": "https://jobs.example.com/flutter-1",
            "description": "Flutter and Dart role",
            "postedAt": today,
        }]

        class Response:
            def __init__(self, body):
                self.body = json.dumps(body).encode("utf-8")
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return self.body

        def fake_urlopen(request, timeout):
            requests.append(request)
            if request.method == "POST":
                return Response({"data": {
                    "id": "RUN123", "status": "READY", "defaultDatasetId": "DATA123"
                }})
            if "/actor-runs/" in request.full_url:
                return Response({"data": {"status": "SUCCEEDED", "defaultDatasetId": "DATA123"}})
            if "/datasets/" in request.full_url:
                return Response(dataset_items)
            raise AssertionError("unexpected mocked Apify URL")

        patches = [
            patch.object(jh, "CONFIG_PATH", self.root / "config.json"),
            patch.object(jh, "DATA_DIR", self.root / "data"),
            patch.object(jh, "STORE_PATH", self.root / "data" / "jobs.json"),
            patch.object(jh, "TRACKER_PATH", self.root / "tracker.csv"),
            patch.object(jh, "urlopen", side_effect=fake_urlopen),
            patch.object(jh.time, "sleep", return_value=None),
            patch.dict(os.environ, {"APIFY_TOKEN": "test-token-never-print"}),
        ]
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                jh.cmd_fetch(Namespace(source="google-jobs", limit=2, yes=True))

        self.assertEqual(len(requests), 3)
        for request in requests:
            self.assertEqual(request.get_header("Authorization"), "Bearer test-token-never-print")
            self.assertNotIn("test-token-never-print", request.full_url)
        self.assertNotIn("test-token-never-print", output.getvalue())
        self.assertIn('"added": 1', output.getvalue())
        store = json.loads((self.root / "data" / "jobs.json").read_text(encoding="utf-8"))
        self.assertEqual(store["J0001"]["company"], "RealCo")
        self.assertEqual(store["J0001"]["source"], "google-jobs")
        self.assertEqual(store["J0001"]["source_platform"], "Google Jobs")

    def test_ingest_filters_and_dedupes(self):
        out = self.run("ingest", "samples/sample_jobs.json", "--source", "synthetic").stdout
        stats = json.loads(out.split("Ingest report:")[1])
        self.assertEqual(stats["added"], 3)       # s1, s2, s6
        self.assertEqual(stats["duplicate"], 1)   # s1b
        self.assertEqual(stats["outside_targets"], 1)  # s3
        self.assertEqual(stats["stale"], 1)       # s4
        self.assertEqual(stats["irrelevant"], 1)  # s5
        # re-ingest adds nothing
        out2 = self.run("ingest", "samples/sample_jobs.json", "--source", "synthetic").stdout
        self.assertEqual(json.loads(out2.split("Ingest report:")[1])["added"], 0)

    def test_verified_listing_metadata_and_global_market_ingest(self):
        raw_dir = self.root / "data" / "raw"
        raw_dir.mkdir(parents=True)
        listing = {
            "id": "AE-2026-004",
            "title": "Mobile App Developer (iOS / Android / Flutter)",
            "company": "Asaary UAE",
            "location": "Dubai, United Arab Emirates",
            "url": "https://asaary.ae/careers/mobile-app-developer-uae",
            "source_url": "https://asaary.ae/careers/mobile-app-developer-uae",
            "source_platform": "Official employer careers site",
            "description": "Build Flutter apps for iOS and Android. Integrate Firebase, push notifications, REST APIs and barcode scanning.",
            "salary": "AED 15,000 to 24,000 a month",
            "experience": "3+ years building and shipping consumer apps in Flutter, React Native, or native Swift/Kotlin.",
            "experience_level": "3+ years",
            "experience_band": "Mid",
            "work_arrangement": "On-site",
            "country_region": "United Arab Emirates",
            "visa_sponsorship": "Yes",
            "visa_notes": "Employer states company-sponsored UAE residence visa.",
            "application_deadline": "2027-01-26",
            "posted": jh.date.today().isoformat(),
            "verified_date": jh.date.today().isoformat(),
        }
        fixture = raw_dir / "verified_listing.json"
        fixture.write_text(json.dumps([listing]), encoding="utf-8")
        result = self.run("ingest", "data/raw/verified_listing.json", "--source", "employer-web-verified")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.split("Ingest report:")[1])
        self.assertEqual(report["added"], 1)
        store = json.loads((self.root / "data" / "jobs.json").read_text(encoding="utf-8"))
        job = store["J0001"]
        self.assertEqual(job["source_platform"], "Official employer careers site")
        self.assertEqual(job["source_url"], listing["source_url"])
        self.assertEqual(job["country_region"], "United Arab Emirates")
        self.assertEqual(job["work_arrangement"], "On-site")
        self.assertEqual(job["verification_status"], "verified")
        self.assertEqual(job["visa_sponsorship"], "Yes")
        self.assertEqual(job["salary"], listing["salary"])
        self.assertIn("Location 8/10", job["score_reasons"])
        self.assertEqual(self.run("dashboard").returncode, 0)
        html = (self.root / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("Official employer careers site", html)
        self.assertIn("Dubai, United Arab Emirates", html)
        self.assertIn("company-sponsored UAE residence visa", html)
        self.assertIn("https://asaary.ae/careers/mobile-app-developer-uae", html)
        self.assertIn(jh.date.today().isoformat(), html)
        self.assertIn("2027-01-26", html)
        again = self.run("ingest", "data/raw/verified_listing.json", "--source", "employer-web-verified")
        self.assertEqual(json.loads(again.stdout.split("Ingest report:")[1])["duplicate"], 1)

    def test_job_ids_continue_after_gaps(self):
        self.assertEqual(jh.next_job_id({"J0004": {}, "J0002": {}}), "J0005")

    def test_source_platform_labels_use_listing_host(self):
        self.assertEqual(
            jh.source_platform_label("greenhouse-lever", "https://boards.greenhouse.io/acme/jobs/1"),
            "Greenhouse",
        )
        self.assertEqual(
            jh.source_platform_label("employer-verified-web", "https://example.com/careers/flutter"),
            "Official employer site",
        )

    def test_job_expiration_date_aliases_are_mapped(self):
        for key in ["application_deadline", "applyBy", "validThrough", "endDate", "close_date"]:
            self.assertEqual(jh.pick({key: "2027-01-26"}, "application_deadline"), "2027-01-26")

    def test_dashboard_marks_user_reported_prior_application_without_bypassing_gate(self):
        raw_file = self.root / "data" / "prior_application.json"
        raw_file.write_text(json.dumps([{
            "title": "Flutter Developer",
            "company": "AppliedCo",
            "location": "Remote, India",
            "applyUrl": "https://jobs.example.com/flutter",
            "description": "Build Flutter and Dart mobile apps with REST APIs.",
            "postedAt": jh.date.today().isoformat(),
        }]), encoding="utf-8")
        result = self.run("ingest", "data/prior_application.json", "--source", "greenhouse-lever")
        self.assertEqual(result.returncode, 0, result.stderr)
        store_path = self.root / "data" / "jobs.json"
        store = json.loads(store_path.read_text(encoding="utf-8"))
        tracker_status = store["J0001"]["status"]
        store["J0001"]["user_reported_applied"] = True
        store_path.write_text(json.dumps(store), encoding="utf-8")
        self.assertNotEqual(self.run("prepare", "J0001").returncode, 0)

        self.assertEqual(self.run("dashboard").returncode, 0)
        html = (self.root / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn('"user_reported_applied": true', html)
        self.assertIn("Applied (reported)", html)
        self.assertIn("Previously applied · reported by you", html)
        self.assertIn('apply=!sample&&!already?safeUrl', html)
        self.assertEqual(json.loads(store_path.read_text(encoding="utf-8"))["J0001"]["status"], tracker_status)

    def test_approval_gate(self):
        self.run("ingest", "samples/sample_jobs.json", "--source", "synthetic")
        r = self.run("mark-applied", "J0001", "--confirm-submitted")
        self.assertNotEqual(r.returncode, 0)                 # blocked: no approval
        self.assertNotEqual(self.run("approve", "J0001").returncode, 0)  # must prepare first
        self.assertEqual(self.run("prepare", "J0001").returncode, 0)
        self.assertEqual(self.run("approve", "J0001").returncode, 0)
        self.assertNotEqual(self.run("mark-applied", "J0001").returncode, 0)  # needs flag
        self.assertEqual(self.run("mark-applied", "J0001", "--confirm-submitted").returncode, 0)
        self.assertNotEqual(self.run("mark-applied", "J0001", "--confirm-submitted").returncode, 0)  # no double apply
        self.assertNotEqual(self.run("set-status", "J0002", "Applied").returncode, 0)  # bypass blocked

    def test_record_existing_external_application_requires_confirmation_and_date(self):
        self.run("ingest", "samples/sample_jobs.json", "--source", "synthetic")
        applied_date = jh.date.today().isoformat()
        blocked = self.run(
            "record-existing-application", "J0001", "--applied-date", applied_date
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("--confirm-submitted", blocked.stderr)

        recorded = self.run(
            "record-existing-application", "J0001", "--applied-date", applied_date,
            "--confirm-submitted",
        )
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertIn("No application was submitted by this command", recorded.stdout)
        store = json.loads((self.root / "data" / "jobs.json").read_text(encoding="utf-8"))
        self.assertEqual(store["J0001"]["status"], "Applied")
        self.assertEqual(store["J0001"]["date_applied"], applied_date)
        expected_followup = jh.date.fromordinal(jh.date.today().toordinal() + 7).isoformat()
        self.assertEqual(store["J0001"]["follow_up_date"], expected_followup)
        self.assertFalse(store["J0001"].get("user_reported_applied", False))
        self.assertEqual(self.run("dashboard").returncode, 0)
        html = (self.root / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn('"date_applied": "' + applied_date + '"', html)
        self.assertIn("Application recorded", html)
        self.assertIn("Follow up by", html)
        self.assertNotEqual(
            self.run("record-existing-application", "J0001", "--applied-date", applied_date,
                     "--confirm-submitted").returncode,
            0,
        )

    def test_export_review(self):
        self.run("ingest", "samples/sample_jobs.json", "--source", "synthetic")
        missing = self.run("export-review", "J9999")
        self.assertNotEqual(missing.returncode, 0)
        before = self.run("export-review", "J0001")
        self.assertEqual(before.returncode, 0)
        self.assertIn("=== Job details (J0001) ===", before.stdout)
        self.assertIn("=== Score reasons ===", before.stdout)
        self.assertIn("=== Packet file path ===", before.stdout)
        self.assertIn("J0001_", before.stdout)
        self.assertIn("not created yet", before.stdout)
        store = json.loads((self.root / "data" / "jobs.json").read_text(encoding="utf-8"))
        rec = store["J0001"]
        self.assertIn(rec["company"], before.stdout)
        self.assertIn(rec["title"], before.stdout)
        self.assertIn(rec["score_reasons"], before.stdout)
        self.assertNotIn(rec["status"], ("Pending Approval", "Ready to Apply", "Applied"))
        self.assertEqual(self.run("prepare", "J0001").returncode, 0)
        after = self.run("export-review", "J0001")
        self.assertEqual(after.returncode, 0)
        self.assertIn("# ", after.stdout)
        self.assertIn(rec["company"], after.stdout)
        self.assertNotIn("not created yet", after.stdout)
        store2 = json.loads((self.root / "data" / "jobs.json").read_text(encoding="utf-8"))
        self.assertEqual(store2["J0001"]["status"], "Pending Approval")
        self.assertEqual(store2["J0001"]["approved_at"], "")

    def test_dashboard(self):
        empty = self.run("dashboard")
        self.assertEqual(empty.returncode, 0)
        path = self.root / "dashboard.html"
        self.assertTrue(path.exists())
        html = path.read_text(encoding="utf-8")
        self.assertIn("Minimum match score", html)
        self.assertIn('id="status"', html)
        self.assertIn("data-theme", html)
        self.assertNotIn("<script src=", html)
        self.assertNotIn("<link ", html)
        self.run("ingest", "samples/sample_jobs.json", "--source", "synthetic")
        self.assertEqual(self.run("dashboard").returncode, 0)
        html = path.read_text(encoding="utf-8")
        self.assertIn("J0001", html)
        for control in ["sourceFilter", "regionFilter", "modeFilter", "visaFilter", "experienceFilter", "status", "minScore"]:
            self.assertIn(f'id="{control}"', html)
        for label in ["Tracked opportunities", "Source platform", "Visa sponsorship", "Experience level", "Open employer listing"]:
            self.assertIn(label, html)
        for label in ["Published", "Apply by / closing", "Last verified", "Not stated"]:
            self.assertIn(label, html)
        self.assertIn("Sample only", html)
        self.assertIn('sample=j.source==="synthetic"', html)
        self.assertIn('data-job-status=', html)
        self.assertIn("STATUS_STORAGE_KEY", html)
        self.assertIn("saved in this browser", html)
        self.assertIn("Confirm you already submitted", html)
        self.assertIn('currentAppliedDate(j)||"date not recorded"', html)
        self.assertNotIn('esc(appliedDate||', html)
        self.assertNotIn('href="https://boards.example.com', html)
        store = json.loads((self.root / "data" / "jobs.json").read_text(encoding="utf-8"))
        sample = next(iter(store.values()))
        self.assertIn(sample["company"], html)
        self.assertIn(sample["title"], html)

    def test_github_pages_dashboard_is_static_and_strips_personal_application_state(self):
        self.run("ingest", "samples/sample_jobs.json", "--source", "synthetic")
        store_path = self.root / "data" / "jobs.json"
        store = json.loads(store_path.read_text(encoding="utf-8"))
        for record in store.values():
            record["verification_status"] = "verified"
            record["needs_review"] = False
        store["J0001"].update({
            "status": "Applied",
            "date_applied": "2026-11-20",
            "follow_up_date": "2026-11-27",
            "user_reported_applied": True,
        })
        store_path.write_text(json.dumps(store), encoding="utf-8")

        result = self.run("dashboard", "--github-pages")
        self.assertEqual(result.returncode, 0, result.stderr)
        public_file = self.root / "docs" / "index.html"
        self.assertTrue(public_file.exists())
        html = public_file.read_text(encoding="utf-8")
        self.assertIn("const PUBLIC_MODE = true", html)
        payload = json.loads(re.search(r"const JOBS = (.*);", html).group(1))
        self.assertTrue(payload)
        self.assertTrue(all(job["status"] == "Discovered" for job in payload))
        self.assertTrue(all(job["match_score"] is None and job["match_category"] == "Unscored" for job in payload))
        self.assertTrue(all("date_applied" not in job for job in payload))
        self.assertTrue(all("follow_up_date" not in job for job in payload))
        self.assertTrue(all("user_reported_applied" not in job for job in payload))
        self.assertNotIn("2026-11-20", html)
        self.assertIn("saved in this browser", html)
        ignore = (self.root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("config.json", ignore)
        self.assertIn("resumes/", ignore)
        example = json.loads((self.root / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example["candidate"]["name"], "")
        self.assertIsNone(example["candidate"]["current_ctc_lpa"])
        self.assertEqual(example["salary"]["priority_min_lpa"], 0)

    def test_live_dashboard_sync_button_uses_manual_github_action_and_keeps_token_secret(self):
        template = (self.root / "dashboard_template.html").read_text(encoding="utf-8")
        workflow = (self.root / ".github" / "workflows" / "sync-jobs.yml").read_text(encoding="utf-8")
        self.assertIn('href="https://github.com/satwinder777/jobhunter/actions/workflows/sync-jobs.yml"', template)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("${{ secrets.APIFY_TOKEN }}", workflow)
        self.assertIn('default: "12"', workflow)
        self.assertIn('"5"', workflow)
        self.assertIn('"12"', workflow)
        self.assertIn('--limit "${{ inputs.limit }}" --yes', workflow)
        self.assertNotIn("schedule:", workflow)
        self.assertNotIn("APIFY_TOKEN=", template)
        self.assertIn('job.get("verification_status") == "verified"', workflow)

    def test_ingest_rejects_placeholder_and_public_dashboard_hides_unverified(self):
        items = [
            {"title": "Flutter Developer", "company": "Example Tech",
             "location": "Bengaluru, India", "url": "https://jobs.example/placeholder",
             "description": "Sample description for a Flutter Developer role. Real listings include the full job description."},
            {"title": "Flutter Engineer", "company": "Example Tech",
             "location": "Bengaluru, India",
             "description": "Build Flutter apps for customers."},
        ]
        source = self.root / "unverified_jobs.json"
        source.write_text(json.dumps(items), encoding="utf-8")
        result = self.run("ingest", str(source), "--source", "google-jobs")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(re.search(r"Ingest report: (\{.*\})", result.stdout).group(1))
        self.assertEqual(report["invalid"], 1)
        self.assertEqual(report["invalid_placeholder"], 1)
        self.assertEqual(report["placeholder_description"], 1)
        self.assertEqual(report["missing_apply_url"], 1)
        self.assertEqual(report["needs_review_added"], 1)
        self.assertEqual(report["unverified_added"], 1)
        store = json.loads((self.root / "data" / "jobs.json").read_text())
        self.assertEqual(len(store), 1)
        job = store["J0001"]
        self.assertEqual(job["verification_status"], "unverified")
        self.assertTrue(job["needs_review"])
        self.assertEqual(job["url"], "")
        self.assertEqual(job["verified_date"], "")
        self.assertNotIn("placeholder", job["description"].lower())
        self.assertEqual(self.run("dashboard", "--github-pages").returncode, 0)
        public = (self.root / "docs" / "index.html").read_text(encoding="utf-8")
        payload = json.loads(re.search(r"const JOBS = (.*);", public).group(1))
        self.assertEqual(payload, [])

    def test_public_dashboard_only_contains_verified_jobs_with_apply_links(self):
        self.run("ingest", "samples/sample_jobs.json", "--source", "synthetic")
        store_path = self.root / "data" / "jobs.json"
        store = json.loads(store_path.read_text(encoding="utf-8"))
        store["J0001"]["verification_status"] = "verified"
        store["J0001"]["verification_note"] = ""
        store["J0001"]["needs_review"] = False
        store["J0002"]["verification_status"] = "verified"
        store["J0002"]["url"] = ""
        store_path.write_text(json.dumps(store), encoding="utf-8")
        result = self.run("dashboard", "--github-pages")
        self.assertEqual(result.returncode, 0, result.stderr)
        html = (self.root / "docs" / "index.html").read_text(encoding="utf-8")
        payload = json.loads(re.search(r"const JOBS = (.*);", html).group(1))
        self.assertEqual([job["job_id"] for job in payload], ["J0001"])
        self.assertEqual(payload[0]["verification_status"], "verified")

    def test_incomplete_flutter_result_is_visible_but_unverified(self):
        source = self.root / "incomplete_jobs.json"
        source.write_text(json.dumps([{
            "title": "Flutter Engineer", "description": "Build Flutter apps for a product team."
        }]), encoding="utf-8")
        result = self.run("ingest", str(source), "--source", "google-jobs")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(re.search(r"Ingest report: (\{.*\})", result.stdout).group(1))
        self.assertEqual(report["added"], 1)
        job = json.loads((self.root / "data" / "jobs.json").read_text())["J0001"]
        self.assertEqual(job["verification_status"], "unverified")
        self.assertIn("Location not provided", job["verification_note"])
        self.assertIn("Company name not provided", job["verification_note"])
        self.assertEqual(self.run("dashboard").returncode, 0)
        html = (self.root / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("Company not stated by source", html)
        self.assertIn("Role title not stated by source", html)

    def test_older_employer_checked_records_keep_verified_badge_without_fake_date(self):
        self.run("ingest", "samples/sample_jobs.json", "--source", "synthetic")
        store = json.loads((self.root / "data" / "jobs.json").read_text())
        # Model a pre-verification-schema employer record, which has no verification fields.
        rec = next(iter(store.values()))
        rec["source"] = "employer-web-verified"
        rec.pop("verification_status", None)
        rec["verified_date"] = ""
        (self.root / "data" / "jobs.json").write_text(json.dumps(store), encoding="utf-8")
        self.assertEqual(self.run("dashboard").returncode, 0)
        html = (self.root / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("Verified listing", html)
        self.assertIn("date not recorded", html)

    def test_provider_verified_dates_do_not_mark_automatically_verified(self):
        rec = jh.build_record({
            "title": "Flutter Engineer", "company": "Acme", "url": "https://jobs.example/1",
            "verified_date": "2026-11-29",
        }, "google-jobs", json.loads((self.root / "config.json").read_text()))
        self.assertEqual(rec["verification_status"], "unverified")
        self.assertEqual(rec["verified_date"], "")

if __name__ == "__main__":
    unittest.main()
