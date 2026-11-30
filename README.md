# GitHub UiPath Search

Searches every repository of a GitHub **user or organization** for UiPath
workflows that mention a set of search terms, and reports what it finds.

For each repository it:

1. **Matches file paths** (Tier 1): every file and folder name is tokenized
   and compared with the terms.
2. **Reads UiPath content** (Tier 2): each `.xaml` and `project.json` is
   fetched and its invoked workflows, selectors, activity names, arguments
   and custom activities are matched.
3. **Scans the Object Repository**: the friendly names of `.objects` nodes
   (App -> Screen -> Element).

Results go to a timestamped three-sheet `.xlsx` workbook plus a `.json`
report. Under GitHub Actions the top matches are also shown on the run page.
It uses only the Python standard library (3.8+): there is nothing to install.

## Quick start: run it from GitHub Actions

1. Open the repository's **Actions** tab and pick **UiPath Search**.
2. Click **Run workflow** and fill in:
   - **search_terms**: comma-separated, e.g. `cancel,business partner`
   - **owner**: the user or organization to search (blank = this
     repository's owner)
   - optionally **include_forks** / **include_archived**
3. When the run finishes, read the summary on the run page and download the
   **search-results** artifact (the `.xlsx` workbook and `.json` report).

The workflow uses the built-in `GITHUB_TOKEN`, which can read **public**
repositories of any owner. To search **private** repositories, create a
[fine-grained personal access token](https://github.com/settings/personal-access-tokens/new)
with **Contents: Read-only** and **Metadata: Read-only** on those
repositories, and save it as a repository secret named **`SEARCH_TOKEN`**
(Settings -> Secrets and variables -> Actions). The workflow uses it
automatically when it exists.

The **Tests** workflow runs the unit tests on every push and pull request.

## Email the report (Gmail)

The **UiPath Search** workflow can email the Excel workbook and JSON report
after every run, with the run summary as the message body and a link to the
run. Setup takes a few minutes and is done once:

1. Turn on **2-Step Verification** for the Google account
   ([myaccount.google.com/security](https://myaccount.google.com/security)).
   Gmail only issues App Passwords to accounts with it enabled.
2. Create an **App Password** at
   [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords)
   (name it e.g. "GitHub UiPath Search"). Google shows a 16-character
   password once; copy it.
3. In this repository go to **Settings -> Secrets and variables -> Actions ->
   New repository secret** and add:

   | Secret | Value |
   |--------|-------|
   | `GMAIL_USERNAME` | the Gmail address that sends the report |
   | `GMAIL_APP_PASSWORD` | the 16-character App Password (spaces are fine) |
   | `REPORT_EMAIL_TO` | optional: comma-separated recipients; default is `GMAIL_USERNAME` |

4. Run the workflow. The **send_email** box is ticked by default; untick it
   to skip the email for one run.

The addresses live in secrets, so they never appear in this public
repository. If the secrets are missing the email step is skipped and the run
still succeeds. A wrong password fails the **Email report** step with a
message pointing at the App Password. When nothing matches, an email is still
sent saying so, without a workbook. To stop using it, delete the App Password
in your Google account (that revokes it immediately) and remove the secrets.

`send_report.py` uses only the standard library and also works with other
SMTP providers through `SMTP_HOST` and `SMTP_PORT` (465 = TLS, 587 =
STARTTLS).

## Scoring

The **reported `Score`** is a static value per `Match Type`:

| Match Type | Score | Meaning |
| --- | --- | --- |
| `Activity` | 7 | Search term matched the XAML/activity filename |
| `invoked-workflow` | 6 | Search term matched an invoked XAML filename |
| `Activity Reference` | 5 | Search term matched workflow content within the XAML |
| `argument` | 4 | Search term matched an argument name or value |
| `invoked-workflow-path` | 3 | Search term matched the path/folder of an invoked workflow |
| `path` | 2 | Search term matched a file path or folder name |
| `selector` | 1 | Search term matched selector content within the XAML |

`Score` is **per row**, not a per-file total: a file with a `path` row and an
`Activity` row shows 2 and 7 on those rows. The tiered points below
(+10/+5/+2) are **internal only**: they decide *whether* a term matches and are
never reported as the Score.

Matching is **token- and segment-aware**, not a raw substring test. A file path
is split into `/`-delimited segments, and each segment is tokenized on spaces,
`_`, `-`, and `.` with acronym-aware camelCase splitting. Opaque
mixed-alphanumeric runs (hashes, GUIDs, base64-like names such as
`0NClc_z0fd0yUt3ZCrmHDqQ`) are kept as a single non-decomposable token so they
can never be matched by an interior fragment.

For each comma-separated term, the single best class it achieves against any
non-excluded segment is scored, and the per-term bests are summed:

| Class | Fires when | Points |
|-------|-----------|--------|
| whole-segment exact | the term equals a whole segment (case-insensitive) | **+10** |
| whole-token exact | the term equals a whole token inside a segment | **+5** |
| token prefix/suffix | the term is a token-boundary prefix or suffix of a token (and not equal to it), e.g. `nav` -> `Navigate` | **+2** |
| in-token substring | the term only appears inside a token, not boundary-aligned (e.g. `crm` inside `z0fd0yUt3ZCrmHDqQ`) | **0** |

A **multi-word term** (e.g. `business partner`) matches only when its words
appear as a consecutive run of tokens: **+10** when a segment's tokens equal the
term's words exactly, **+5** for a consecutive-token run within one segment or
across an adjacent non-excluded pair of segments, **0** otherwise. The
prefix/suffix `+2` class does not apply to multi-word terms. So
`Business_Partner_Search` -> `+5` but `PartnerBusinessList` (order differs)
-> `0`.

> **Note.** The old substring `+3` rule is removed: hash/obfuscated false
> positives (such as `crm` matching inside an object-repository hash) do not
> match at all. Reported scores are the static per-Match-Type values above and
> are not comparable to pre-change runs.

## Output workbook (`.xlsx`)

The tool writes a single timestamped `results_YYYYMMDD_HHMMSS.xlsx` workbook
with exactly **three sheets**, in this order: `Xaml Results`,
`object Repo Results`, `Results Guide`.

### Sheet 1 — `Xaml Results`

Every result row whose `Match Type` is **not** `object-repository` (path rows
and the content-mode Tier-2 rows). Columns, in order (7):

```
Repository | Score | File Path | Match Reason | Match Type | Matched Term | Matched Context
```

- `Repository`, `Score`, `File Path` — the repository name, the static score of this
  row's `Match Type` (see the table above), and the matched repository path.
  Rows are sorted by `Score` descending, then `Repository`, `File Path`,
  `Matched Term` (case-insensitive).
- `Match Reason` — a human-readable sentence (always populated) naming the
  term, what it matched, and where. For a path match it names the path, e.g.
  `term 'crm' matched token 'CRM' in segment '01 Navigate To Open CRMDesk.xaml'`.
  Clauses for multiple terms are joined with `; `; a cross-segment multi-word
  match uses `term '...' matched tokens 'A','B' across segments 'X'/'Y'`. For a
  content-only match (the path did not match) it instead describes the content
  hit, e.g. `term 'business partner' matched activity reference 'Open BusinessPartner'`.
  Each Sheet 1 row's own `Match Reason` describes that row's term and type
  (`term '<t>' matched <match type> '<context>'`).
- `Match Type` — one of the seven values in the scoring table above
  (object-repository matches go to Sheet 2, not here).
- `Matched Term`, `Matched Context` — always filled. For a `path` row they are
  the search term and the matched path segment text; for content rows they are
  the term and the matched value.

A single file can produce multiple Sheet 1 rows (one per distinct
`(Match Type, Matched Term, Matched Context)`), each with its own static
`Score`. `object-repository` rows stay on Sheet 2.

#### Path rows

Every file whose own path matches gets **one `path` row per matched term**,
listed **before** its content rows. `Matched Term` is the term, `Matched
Context` is the matched path segment text (`A/B` for a cross-segment match),
and the row's `Match Reason` is that term's own path clause. For example,
`Customer Portal - Reconciler/Teststep/01 Navigate To Open CRMDesk.xaml` with
terms `reconciler,crm` yields `path | reconciler | Customer Portal - Reconciler`
and `path | crm | 01 Navigate To Open CRMDesk.xaml`.

Path matching applies to **all** non-excluded files (`.xlsx`, `.json`, `.java`
too), not only `.xaml`/`project.json`; only `.xaml`/`project.json` files are
fetched for content. Non-xaml files therefore appear as path-only results with
no JSON report entry, and a `.xaml` whose fetch returns 404 still gets its path
rows.

#### Activity vs Activity Reference

A display-name/custom-activity hit is `Activity` when the term matches the
`.xaml` file's own filename (same token rules as path matching), otherwise
`Activity Reference`.

- `Teststep/01 Navigate To Open CRMDesk.xaml`, term `crm`, activity
  `01 Navigate To Open CRMDesk` -> `Activity`.
- `Testcase/REG_TC_001_..._UK.xaml` (no `crm` in its filename) containing the
  activity `09 CRM Desk - Expand and Select the Billing Operations`, term
  `crm` -> `Activity Reference`.

#### invoked-workflow vs invoked-workflow-path

An invoked workflow value is normalized (`\` and `/` treated alike). If the
term matches the invoked file's **filename**, the row is `invoked-workflow`
(this wins when the folder also matches); if it matches only a **folder**
segment, the row is `invoked-workflow-path`. `Matched Context` is the full
invoked value as stored. For the invoked file
`Customer Portal - Reconciler\Teststep\01 Navigate To Open CRMDesk.xaml`:
`crm` -> `invoked-workflow`, `reconciler` -> `invoked-workflow-path`.

### Sheet 2 — `object Repo Results`

Only `object-repository` matches (content mode). Columns, in order (5):

```
Repository | Matched Term | Object Chain | Node Name | Node Type
```

There is **no Score column** on this sheet (its values were only ever 10 or 5
and carried no useful meaning). Row order is unchanged: the best token matches
still come first, but the number is not shown.

- `Repository` — the repository name.
- `Matched Term` — the hitting term (lower-cased).
- `Object Chain` — the `App->Screen->Element` display chain, e.g.
  `AcmeHomeScreen->BusinessPartner->btn_Cancel`.
- `Node Name` — the last element of the chain (e.g. `btn_Cancel`).
- `Node Type` — the matched node's `Type` (`Element`/`Screen`/`App`).

### Sheet 3 — `Results Guide`

Always created after the other two (whenever there is at least one result).
Layout:

- Row 1: `Search Configuration` | `Value`.
- Row 2: `Search Terms Used` | the `SEARCH_TERMS` value split on commas,
  trimmed, empties dropped, original case, joined with `, ` (e.g.
  `reconciler, crm, business partner`).
- Row 3: blank.
- Row 4: `Match Type` | `Score` | `Meaning`, followed by the seven rows of the
  scoring table above in descending score order.

All sheets are created with their header row (Sheet 2 may have no data rows if
no object-repository names matched). A JSON report is written beside
the workbook (see below).

## Path exclusion (UiPath internal folders)

Paths that live under UiPath's machine-generated folders are skipped entirely:
they are never scored, never written, and never content-fetched. Exclusion has
two parts:

- An always-on rule: any path segment that **starts with `.`** is excluded
  (covers `.data`, `.images`, `.design`, `.git`, and any future dot-folder),
  except a final file name on the `INCLUDE_DOTFILES` allow-list (empty by
  default, see below).
- A default explicit set of 11 segment names (matched case-insensitively):
  `.objects, .entities, .local, .tmh, .screenshots, .settings, .templates,
  .storage, .package, .project, .codedworkflows`.

The `EXCLUDE_PATHS` variable overrides the explicit set:

- **Unset** — the default 11-name set plus the always-on dot-prefix rule.
- **A comma-separated list of segment names** — your list **replaces** the
  default explicit set (names are trimmed, lower-cased, and a leading dot is
  optional, so `objects` and `.objects` both match the segment `.objects`).
  The always-on dot-prefix rule stays active. Because dot-folders are already
  covered by the dot-prefix rule, a bare name is mainly useful for a non-dot
  segment, e.g. `EXCLUDE_PATHS=node_modules` excludes the `node_modules`
  segment.
- **Empty string** (`EXCLUDE_PATHS=`) — exclusion is **fully disabled**: the
  explicit set is empty and the dot-prefix rule is turned off, so every path is
  eligible again (useful for debugging).

Dot-**folders** are always excluded (`.git/`, `.objects/`, `.github/`, ...),
wherever they appear in the path. The dot-prefix rule is lifted only for the
final path segment (the file name) when it is on the `INCLUDE_DOTFILES`
allow-list, which is empty by default. With `INCLUDE_DOTFILES=.travis.yml`,
`booking/.travis.yml` is found by a term such as `yml` or `travis`, but
`.git/.travis.yml` is still excluded. Allowed dot-files are searched **by path only**: like any
non-xaml file, their content is not fetched or searched. The allow-list does
not bypass `EXCLUDE_PATHS` names.

- **Unset** — empty: no dot-files are searched.
- **A comma-separated list of file names** — replaces the default (names are
  trimmed and compared case-insensitively; the leading dot is part of the
  name, e.g. `.travis.yml,.eslintrc.json`).
- **Empty string** (`INCLUDE_DOTFILES=`) — allow-list disabled, so every
  dot-file is excluded.

### UiPath sidecar files

UiPath Studio writes a `<name>.xaml.json` (metadata) and `<name>.xaml.svg`
(thumbnail) next to every `<name>.xaml`. These sidecars mirror the real
workflow and would only add duplicate rows, so they are **always dropped** —
only the `.xaml` itself is scored. This is not affected by `EXCLUDE_PATHS`.
Plain `.json`/`.svg` files (e.g. `project.json`, test-data sheets) are **not**
dropped.

Windows `Zone.Identifier` marker files (`name.ext:Zone.Identifier`, shown
with a private-use character in place of the `:` in git) are also **always
dropped** in every mode, so they never add noise rows.

## Scan depth (always a deep scan)

The tool **always** performs the full, deep scan — there is no path-only mode,
and any `SEARCH_MODE` environment variable is ignored. For every repository it
scores file paths (Tier 1) **and**, after excluding UiPath internal folders,
fetches the raw text of each candidate `.xaml` and `project.json` to extract
structured UiPath references (invoked workflows, UI selectors, activity display
names, arguments/variables, custom activities), token-matching search terms
against those values. Paths are matched for every non-excluded file (not
only candidates), while content is fetched only for `.xaml`/`project.json`.
It also scans the Object Repository (below).

A **JSON report** is written alongside the `.xlsx` whenever a `.xaml`, `project.json` or Object Repository match exists (path-only matches have no report entry), correlated by
filename: the workbook stem with a `.json` extension (so
`results_YYYYMMDD_HHMMSS.xlsx` -> `results_YYYYMMDD_HHMMSS.json`, and
`out.xlsx` -> `out.json`). It is a JSON array of per-file objects, ordered by
descending score, each carrying `repository`, `file_path`, `score` (the highest
static score among that file's Sheet 1 rows),
`default_branch`, `matched_terms`, and the extracted
`invoked_workflows`/`selectors`/`display_names`/`arguments`/`activities`/`text_snippets`
arrays, plus an `object_repository` section.

### Object Repository matching

In `content` mode the tool additionally scans each repository's UiPath **Object
Repository** and reports every repository node whose friendly name matches a
search term. UiPath stores the Object Repository under `.objects/` as a tree of
hash-named folders; the human-readable name of each node lives in a `.metadata`
JSON file inside the folder (not in the folder name). The node `Type` order is
`Library -> App -> AppVersion -> Screen -> Element`, and Elements can nest to
arbitrary depth. Because `.objects` is otherwise excluded, this is a separate,
narrow pass that re-admits **only** `.objects/**/.metadata` blobs — nothing
else under `.objects` (`.type`, `.data`, `.images`, `.design`, or hash leaf
blobs) is fetched, and ordinary path/content scoring still excludes `.objects`
entirely. The tree is rebuilt from each node's `Reference`/`ParentRef`
(authoritative), not from folder nesting.

- **Friendly-name only.** Each search term is matched against the node's
  friendly `Name` alone, reusing the Tier-1 token/segment rules (the `Name` is
  treated as a single segment: `btn_Cancel -> [btn, Cancel]`,
  `BusinessPartnerName -> [Business, Partner, Name]`). A camelCase search term
  keeps its word boundaries, so `BusinessPartner` tokenizes to
  `[Business, Partner]` and matches as a consecutive run.
- **Chain format.** The displayed chain reads `App->Screen->Element` joined by
  `->`. The `Library` root and the `AppVersion` wrapper (e.g. `1.0.0`) are
  **collapsed out** of the chain. The chain runs from the App root down to the
  matched node.
- **Worked examples:**
  - `Cancel` -> `AcmeHomeScreen->BusinessPartner->btn_Cancel`
  - `BusinessPartner` -> matches both the Screen node itself
    (`AcmeHomeScreen->BusinessPartner`) **and** the Element
    `AcmeHomeScreen->BusinessPartner->BusinessPartnerName`.
- **Matching strength (internal).** Each matched node reuses the per-term
  token score to decide whether it matches and in what order rows appear: `+10`
  when the term equals the whole `Name`, `+5` for a whole-token / consecutive
  multi-word run, `+2` for a prefix/suffix of a token. This value is not shown
  in the workbook.
- **Workbook.** Object-repository matches appear on **Sheet 2
  (`object Repo Results`)** with its 5 columns: `Repository`,
  `Matched Term` (the hitting term), `Object Chain` (the `->`-joined chain),
  `Node Name` (the last chain element), and `Node Type`
  (`Element`/`Screen`/`App`). The matched node's `.objects` folder path
  (dirname of its `.metadata`, prefixed with the repository's
  `owner/name`) is recorded on the JSON report; the literal
  `<object-repository>` is the documented fallback if a node's folder path is
  unavailable.
- **JSON.** Each such entry's report carries an `object_repository` array; every
  element is
  `{term, chain, chain_display, node_name, node_type}` where `chain` is the list
  of names from App down to the node and `chain_display` is that list joined by
  `->`.

Object-repository scanning runs **only** in content mode and adds **no new
environment variable**. A malformed `.metadata` file is skipped with a warning
and never aborts the repository.

## Configuration (environment variables)

| Variable | Required | Default | Notes |
|----------|----------|---------|-------|
| `GITHUB_OWNER` | yes | — | GitHub user or organization whose repositories are searched. |
| `SEARCH_TERMS` | yes | — | Comma-separated terms; compared case-insensitively. |
| `GITHUB_TOKEN` | no | — | GitHub token. Never logged. Without one the tool runs anonymously: public repositories only, 60 API requests/hour. Interactive fallback uses a hidden `getpass` prompt. |
| `GITHUB_API_URL` | no | `https://api.github.com` | API base URL. For GitHub Enterprise Server use `https://<host>/api/v3`. GitHub Actions sets this automatically. |
| `INCLUDE_FORKS` | no | `false` | `true` to also search forked repositories. |
| `INCLUDE_ARCHIVED` | no | `true` | `false` to skip archived repositories. |
| `MAX_THREADS` | no | `5` | Positive integer: how many **repositories** are scanned at once. Invalid values fall back to the default. |
| `MAX_FILE_THREADS` | no | `4` | Positive integer: file/metadata fetch concurrency **within** one repository (content and object-repository passes). Invalid values fall back to the default. |
| `OUTPUT_FILE` | no | — | Explicit output path. Any extension is normalized to `.xlsx` (e.g. `results.csv` -> `results.xlsx`). If unset, a timestamped `results_YYYYMMDD_HHMMSS.xlsx` is written to the current directory. |
| `OUTPUT_DIR` | no | — | Directory for the timestamped `.xlsx` (used only when `OUTPUT_FILE` is unset). |
| `EXCLUDE_PATHS` | no | default 11-name set | Overrides the explicit UiPath exclude set (see [Path exclusion](#path-exclusion-uipath-internal-folders)). A comma-separated list replaces the default set (dot-prefix rule stays on); an empty string disables exclusion entirely. Env-only. |
| `INCLUDE_DOTFILES` | no | empty | Comma-separated allow-list of dot-file names exempt from the dot-prefix exclusion (final file name only, case-insensitive; dot-folders stay excluded). Matched by path only. Env-only. |
| `LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR`. |

Resolution precedence for `GITHUB_OWNER`, `SEARCH_TERMS` and `GITHUB_TOKEN`:
environment variable -> interactive prompt (only when stdin is a TTY). A
missing owner or search terms is an error; a missing token means anonymous
access.

### Which repositories are searched

- **Organization**: every repository the token can see
  (`/orgs/{owner}/repos?type=all`), private ones included.
- **The token's own user**: all repositories that user owns, private ones
  included (`/user/repos?affiliation=owner`).
- **Any other user**: that user's public repositories.

Forks are skipped unless `INCLUDE_FORKS=true`. Each repository is scanned on
its default branch. Empty repositories are skipped with a warning.

### API usage and rate limits

Each repository costs one call for its file tree (the Git Trees API returns
the whole tree at once) plus one call per `.xaml`, `project.json` and
Object Repository `.metadata` file. An authenticated token allows 5,000
requests/hour (the Actions `GITHUB_TOKEN` allows 1,000 per repository per
hour). When GitHub reports a rate limit the tool waits for the reset (up to
15 minutes) and retries; longer waits stop the run with a clear error.
Peak concurrent requests are about `MAX_THREADS` x `MAX_FILE_THREADS`; lower
them if GitHub reports secondary rate limits.

GitHub truncates trees above 100,000 entries; such a repository is scanned
partially and a warning is logged.

## Run locally

PowerShell:

```powershell
$env:GITHUB_TOKEN = "<your token>"
$env:GITHUB_OWNER = "my-org"
$env:SEARCH_TERMS = "cancel,business partner"
python github_search.py
```

bash:

```bash
GITHUB_TOKEN=<your token> GITHUB_OWNER=my-org SEARCH_TERMS="cancel,business partner" \
  python github_search.py
```

Or copy `.env.example` to `.env`, fill it in, and load it into your shell
(see the comments in that file). If you omit a required variable while
running in an interactive terminal, the tool prompts for it.

## Tests

```bash
python -m unittest discover -v -p "test_*.py"
```

All HTTP and SMTP calls are stubbed; no network access is needed.
