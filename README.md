# Flutter Job Hunter (semi-automatic, human-approved)

Local tracker + scorer + approval gate for Flutter roles in India, the US, the UAE,
and worldwide-remote listings. Pure Python 3 standard library: no package installs.
Apify network calls use `APIFY_TOKEN` and run only with `fetch --yes`; applications are never auto-submitted.

## How real jobs arrive

`fetch` sends configured search inputs to an Apify Actor, waits for the run, saves the raw
dataset under `data/raw/`, then passes its items through the same dedupe, filter, and scoring
pipeline as `ingest`. Actor/search results are **candidates**, not proof that an employer is hiring.
Placeholder descriptions are rejected. Other incomplete candidates stay in the local tracker with
a **Needs review · unverified** banner and a note about missing fields. A missing or malformed
apply URL never becomes clickable. The GitHub Pages dashboard publishes only records explicitly
checked against a live employer careers page, with a valid job URL and no review warning. This
prevents search-provider sample rows and unverified results from appearing as genuine openings.
The dashboard keeps the originating platform (for example, Greenhouse,
Google Jobs, or LinkedIn when that source is enabled) separate from the job's employer listing
URL. Employer-verified listings can also be saved as raw JSON and ingested with
`--source employer-web-verified`.

The enabled Apify sources are Greenhouse/Lever, Google Jobs, and Wellfound. LinkedIn, Indeed,
and Naukri are disabled in `config.json`; Upwork, Freelancer, hrist.tech, and Glassdoor do not
have configured connectors. Google Jobs may index a listing hosted elsewhere, but that is not
a guaranteed direct connection to that platform. The configured Actor search location is still
India; worldwide and visa-supported roles added from verified employer pages are tagged with
their actual market and source. Do not treat missing salary or visa details as confirmed.

The dashboard is an offline snapshot of `data/jobs.json`; opening it does not fetch live jobs.
Run `fetch --yes` for an enabled Actor or ingest a source-checked JSON file, then run
`python3 jobhunter.py dashboard` again to refresh it. The local dashboard can show unverified
candidates for review; `python3 jobhunter.py dashboard --github-pages` includes only verified
records with valid apply links. Each published card shows the source platform and
links to the original listing, plus work arrangement, employer-stated experience, salary in
the listed currency, visa status (Yes, Possible, Not stated, or No), published date, closing
date, and last verification date. **Verified** is reserved for listings ingested from an employer
page that was checked by a person; fetched search results remain **Unverified** until checked.
Missing dates display as `Not stated`; they are never guessed.
Filters cover market, work mode, visa, experience, status, and score. `Verified` means the
listing was checked on that date; confirm it is still open before applying. A prior application
reported by you is labelled `Applied (reported)` and has no apply button until it is recorded.

The per-job status dropdown saves in that browser's `localStorage`. Choosing `Applied` asks for
confirmation and the real submission date; it never submits an application. On GitHub Pages,
these status edits stay in that browser and do not write back to `data/jobs.json` or sync to
another device. The public page does not contain saved application statuses or dates.

## How it fits together
Apify REST API (`fetch --yes`) or source-checked JSON -> raw file in `data/raw/` ->
`jobhunter.py ingest` -> dedupe/filter/score -> `dashboard` snapshot -> `prepare` -> you review
-> `approve` (per job) -> you submit on the employer site ->
`mark-applied --confirm-submitted`.

For an application already submitted before using this tracker, use
`record-existing-application JOB_ID --applied-date YYYY-MM-DD --confirm-submitted`. It only
records the user's confirmation and actual date locally; it does not contact or submit to the
employer. Then regenerate the dashboard.

## Setup
1. `cd flutter_job_hunter`
2. Edit `config.json`: fill `experience_years`, `notice_period`, `current_company`, `resume_path`
   from your resume. Leave `null` if unsure; nothing is guessed.
3. Test: `python3 tests/test_jobhunter.py` (runs in an isolated temporary copy)
4. Try with synthetic data: `python3 jobhunter.py ingest samples/sample_jobs.json --source synthetic`
   (see `samples/sample_output.txt`). Delete `data/` and `tracker.csv` afterwards to start clean.

## Daily use
1. Set the secret in your terminal: `export APIFY_TOKEN="your-token"`.
2. Preview a paid query: `python3 jobhunter.py fetch --source google-jobs --limit 5` (dry run).
3. Run only after reviewing the actor, inputs, and cost: add `--yes` to that command.
4. See results: `python3 jobhunter.py list --min-score 70` and `python3 jobhunter.py dashboard`.
5. `python3 jobhunter.py prepare J0001` -> creates an application draft (Pending Approval).
6. Review it, then `python3 jobhunter.py approve J0001` (this does NOT submit anything).
7. Submit on the official site yourself, then `python3 jobhunter.py mark-applied J0001 --confirm-submitted`.
8. For a job you submitted before preparing it here, backfill it with
   `python3 jobhunter.py record-existing-application J0001 --applied-date YYYY-MM-DD --confirm-submitted`.
   Use the actual submission date; this command only records your confirmation locally.
9. Run `python3 jobhunter.py dashboard` to refresh the offline page, then
   `python3 jobhunter.py summary` for the status recap.

If an Actor-start request returns HTTP 502/504, check **Apify Console → Runs** before starting
another sync. The response can fail after Apify has accepted the run, so an automatic or immediate
retry could create a second paid run.

## Publish the dashboard on GitHub Pages
1. Keep your personal `config.json`, resume, `data/`, `applications/`, and `tracker.csv` local.
   They are in `.gitignore`. For a fresh clone, copy `config.example.json` to `config.json`
   before running the Python tracker.
2. Generate the public-safe page: `python3 jobhunter.py dashboard --github-pages`. This writes
   `docs/index.html`, resets embedded statuses to `Discovered`, hides personalized match scores,
   and excludes applied dates and user-reported application flags. The job listings and source
   links are public information.
3. Create a GitHub repository, then push the project files. For a new local Git setup:

   ```bash
   git init -b main
   git add .gitignore .env.example config.example.json README.md jobhunter.py dashboard_template.html docs samples tests
   git commit -m "Prepare Flutter Job Hunter for GitHub Pages"
   git remote add origin https://github.com/USERNAME/REPOSITORY.git
   git push -u origin main
   ```

   Replace `USERNAME` and `REPOSITORY` with your GitHub values. Do not add `config.json`,
   `.env`, `resumes/`, `data/`, `applications/`, or `tracker.csv`.
4. On GitHub open **Settings → Pages**. Under **Build and deployment**, choose **Deploy from a
   branch**, select `main` and `/docs`, then click **Save**. The site URL is usually
   `https://USERNAME.github.io/REPOSITORY/`.
5. To publish new jobs later, fetch or ingest them locally, run
   `python3 jobhunter.py dashboard --github-pages`, then commit and push `docs/index.html`.
   GitHub Pages does not run the Apify fetch; it only hosts the static page.

### Sync from the live dashboard

The **Sync new jobs** button opens this repository's GitHub Actions workflow. To enable it,
open **Settings → Secrets and variables → Actions → New repository secret**, name the secret
`APIFY_TOKEN`, and paste your Apify token there. The token stays in GitHub Actions and is never
embedded in the page. Then open **Actions → Sync jobs → Run workflow**, choose Greenhouse/Lever
or Google Jobs, and start the run. Select 5 or 12 results (default 12); Apify
may charge for the run. At the configured per-result rates,
12 results are estimated at up to $0.024 for Greenhouse/Lever or $0.072 for Google Jobs; actual
Actor pricing can change. The workflow restores the currently published listings, fetches and
deduplicates new results, rebuilds `docs/index.html`, and pushes the updated page. Reload the
dashboard after the workflow finishes. It does not submit applications or run on a schedule.

Only Greenhouse/Lever and Google Jobs are offered in this manual sync workflow. Other sources
need a supported, enabled Actor and a checked cost/input setup before being added. GitHub Actions
must be allowed to write repository contents so it can publish the refreshed page.

GitHub Pages sites are public on the internet unless your GitHub plan supports private Pages
and you explicitly configure that visibility. Never publish a repository containing personal
profile data or a resume. The status dropdown is browser-local, so other visitors cannot see
your status selections.

## Using this project in Cursor
1. Open this folder as the workspace: File → Open Folder → `flutter_job_hunter`.
2. In the terminal, run tests: `python3 tests/test_jobhunter.py`.
3. Daily commands (same as above): `ingest` → `list` → `prepare` → review with `export-review J0001` → `approve` → you submit yourself → `mark-applied J0001 --confirm-submitted`. Optional: `dashboard` writes an offline `dashboard.html`; `summary` is the status recap.
4. Safety rules in `.cursor/rules/job-hunter.mdc` apply in every Cursor chat: no auto-submit, no invented candidate data, no secrets in code, ask before new dependencies, no login/CAPTCHA/OTP bypass, keep duplicate prevention, and add a test for every feature.

## Safety rules enforced in code
- `mark-applied` is refused without prepare -> approve for that exact job id.
- For an older external submission, `record-existing-application` requires both the actual date
  and `--confirm-submitted`; it only updates the local tracker.
- Applying twice to the same job is refused.
- `set-status` cannot be used to jump to Applied / Ready to Apply.
- Duplicates are detected by company+URL (tracking params stripped), company+source id, and company+title+location.
- Salary is preserved exactly as stated, including its currency. Missing salary stays "Not disclosed";
  the tracker never estimates pay.

## Scoring (0-100, deterministic baseline; Claude adds qualitative review in chat)
Flutter/Dart 30, Experience 10, Architecture 10, Firebase/API 10, Android/native 10,
Salary 10, Location 10, Seniority 10. 85+ Excellent, 70-84 Good, 50-69 Moderate, <50 Not Recommended.
Every job stores a written reason per component in `score_reasons`.

## Files
- `jobhunter.py` CLI | `config.json` profile + search settings | `tracker.csv` (generated)
- `data/jobs.json` master store (generated) | `applications/` per-job packets (generated)
- `.env.example` secrets template (`.env` is git-ignored)

## Not included (be aware)
No browser automation and no scheduler are configured here. See the project notes from Claude.
