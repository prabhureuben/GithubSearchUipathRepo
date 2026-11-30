# -*- coding: utf-8 -*-
#
# Created By: Prabu Munuswamy
#
"""GitLab Intelligent Search Tool.

Searches all projects in a GitLab group (including subgroups) for files whose
paths match a set of search terms, scores the matches, and writes the results
to a timestamped three-sheet .xlsx workbook ('Xaml Results',
'object Repo Results' and 'Results Guide').

Targets Python 3.8+ and uses only the standard library. Configuration is read
from environment variables so the tool runs non-interactively in CI; when a
required value is missing and stdin is a TTY it falls back to an interactive
prompt.
"""

import getpass
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from xml.sax.saxutils import escape as _xml_escape

logger = logging.getLogger("gitlab_search")

# -------------------------------
# CONSTANTS
# -------------------------------
DEFAULT_GITLAB_URL = "https://gitlab.com/api/v4"
DEFAULT_MAX_THREADS = 5
# Per-project file/metadata fetch concurrency (content + object-repo passes).
# Peak simultaneous GitLab API calls is ~ MAX_THREADS x MAX_FILE_THREADS.
DEFAULT_MAX_FILE_THREADS = 4
REQUEST_TIMEOUT = 30          # seconds per HTTP request
MAX_RETRIES = 4               # attempts on retryable failures
BACKOFF_BASE = 1.0            # seconds; backoff = BACKOFF_BASE * (2 ** attempt)

# Accepted SEARCH_MODE values (design S8.1).
SEARCH_MODES = ("path", "content")

# Static reported Score per Match Type (highest first). The internal tiered
# points (+10/+5/+2) only decide WHETHER something matches; the Score shown in
# the workbook is this static value for each row's Match Type.
MATCH_TYPE_SCORES = {
    "Activity": 7,
    "invoked-workflow": 6,
    "Activity Reference": 5,
    "argument": 4,
    "invoked-workflow-path": 3,
    "path": 2,
    "selector": 1,
}
MATCH_TYPE_MEANINGS = {
    "Activity": "Search term matched the XAML/activity filename",
    "invoked-workflow": "Search term matched an invoked XAML filename",
    "Activity Reference":
        "Search term matched workflow content within the XAML",
    "argument": "Search term matched an argument name or value",
    "invoked-workflow-path":
        "Search term matched the path/folder of an invoked workflow",
    "path": "Search term matched a file path or folder name",
    "selector": "Search term matched selector content within the XAML",
}


def static_score(match_type):
    """Static score for a Match Type; unknown/None types score 0."""
    return MATCH_TYPE_SCORES.get(match_type, 0)


def _record_score(rows):
    """Record-level score = highest static Match Type score among the rows.

    Internal +10/+5/+2 tiers only decide whether a match exists; they are not
    the reported score.
    """
    return max((static_score(r.get("match_type")) for r in rows), default=0)

# Module sentinel distinguishing a raw-file 404 (ref/file absent) from real
# content, including an empty string "" (design S8.3).
_NOT_FOUND = object()

# Default UiPath internal dot-folder names to exclude (design S6.1). Stored
# normalized: lower-cased with a single leading dot stripped. A path segment is
# compared the same way. An always-on dot-prefix rule (any segment starting
# with ".") covers .data/.images/.design/.git and any future dot-folder.
# Dot-file names exempt from the dot-prefix rule when INCLUDE_DOTFILES is unset.
DEFAULT_INCLUDE_DOTFILES = frozenset({".gitlab-ci.yml"})
DEFAULT_EXCLUDE_NAMES = frozenset({
    "objects", "entities", "local", "tmh", "screenshots", "settings",
    "templates", "storage", "package", "project", "codedworkflows",
})


# -------------------------------
# TOKENIZER (design S4)
# -------------------------------
_DELIMS = re.compile(r"[ _\-.]+")
_ALPHA_TOKEN = re.compile(r"[A-Za-z][a-z]+|[A-Z]+(?![a-z])")
_HAS_DIGIT = re.compile(r"[0-9]")
_HAS_ALPHA = re.compile(r"[A-Za-z]")


# -------------------------------
# EXCEPTIONS
# -------------------------------
class ConfigError(Exception):
    """Raised when required configuration is missing or invalid."""


class GitLabAPIError(Exception):
    """Raised when a GitLab API call fails (so it is never mistaken for an
    empty result set)."""


# -------------------------------
# CONFIG
# -------------------------------
class Config:
    """Resolved runtime configuration."""

    def __init__(self, gitlab_url, token, group_id, search_input,
                 max_threads, output_file, search_mode="path",
                 exclude_names=None, exclude_dotfolders=True,
                 search_input_raw=None,
                 max_file_threads=DEFAULT_MAX_FILE_THREADS,
                 include_dotfiles=frozenset()):
        self.gitlab_url = gitlab_url
        self.token = token
        self.group_id = group_id
        self.search_input = search_input
        # Original-case search string, used ONLY by object-repository matching
        # so a camelCase term like "BusinessPartner" tokenizes to
        # [Business, Partner] and can match "BusinessPartnerName" as a
        # consecutive run. Path/content matching keep using the lower-cased
        # search_input unchanged. Defaults to search_input when not supplied.
        self.search_input_raw = (search_input if search_input_raw is None
                                  else search_input_raw)
        self.max_threads = max_threads
        # Per-project file/metadata fetch concurrency (levels 2 and 3),
        # independent of project-level max_threads (level 1).
        self.max_file_threads = max_file_threads
        self.output_file = output_file
        self.search_mode = search_mode
        self.exclude_names = (set(DEFAULT_EXCLUDE_NAMES)
                              if exclude_names is None else exclude_names)
        self.exclude_dotfolders = exclude_dotfolders
        # Lower-cased dot-file NAMES exempt from the dot-prefix rule (final
        # path segment only).
        self.include_dotfiles = frozenset(include_dotfiles)


def _resolve(env, is_tty, name, prompt, secret=False):
    """Resolve a single value: env var -> interactive prompt (TTY only)."""
    value = env.get(name)
    if value:
        return value.strip()

    if is_tty:
        if secret:
            value = getpass.getpass(prompt)
        else:
            value = input(prompt)
        return value.strip()

    return ""


def load_config(env=None, is_tty=None):
    """Build a Config from environment variables with an interactive fallback.

    Resolution precedence for each value: environment variable -> interactive
    prompt (only when stdin is a TTY) -> ConfigError naming the missing value.
    """
    if env is None:
        env = os.environ
    if is_tty is None:
        is_tty = sys.stdin.isatty()

    gitlab_url = env.get("GITLAB_URL", "").strip() or DEFAULT_GITLAB_URL

    token = _resolve(env, is_tty, "GITLAB_TOKEN", "Paste GitLab Token: ",
                     secret=True)
    if not token:
        raise ConfigError("GITLAB_TOKEN is required (set the environment "
                          "variable or run interactively).")

    group_id = _resolve(env, is_tty, "GROUP_ID", "Enter Group ID: ")
    if not group_id:
        raise ConfigError("GROUP_ID is required (set the environment "
                          "variable or run interactively).")

    search_input = _resolve(
        env, is_tty, "SEARCH_TERMS",
        "Enter search terms (comma separated): ")
    if not search_input:
        raise ConfigError("SEARCH_TERMS is required (set the environment "
                          "variable or run interactively).")
    # Keep the original-case input for object-repository term tokenization;
    # path/content matching use the lower-cased form.
    search_input_raw = search_input
    search_input = search_input.lower()

    max_threads = DEFAULT_MAX_THREADS
    raw_threads = env.get("MAX_THREADS", "").strip()
    if raw_threads:
        try:
            parsed = int(raw_threads)
            if parsed > 0:
                max_threads = parsed
            else:
                logger.warning("MAX_THREADS must be a positive integer; "
                               "using default %d", DEFAULT_MAX_THREADS)
        except ValueError:
            logger.warning("MAX_THREADS=%r is not an integer; using default "
                           "%d", raw_threads, DEFAULT_MAX_THREADS)

    max_file_threads = DEFAULT_MAX_FILE_THREADS
    raw_file_threads = env.get("MAX_FILE_THREADS", "").strip()
    if raw_file_threads:
        try:
            parsed = int(raw_file_threads)
            if parsed > 0:
                max_file_threads = parsed
            else:
                logger.warning("MAX_FILE_THREADS must be a positive integer; "
                               "using default %d", DEFAULT_MAX_FILE_THREADS)
        except ValueError:
            logger.warning("MAX_FILE_THREADS=%r is not an integer; using "
                           "default %d", raw_file_threads,
                           DEFAULT_MAX_FILE_THREADS)

    output_file = env.get("OUTPUT_FILE", "").strip() or None
    if output_file is None:
        output_dir = env.get("OUTPUT_DIR", "").strip()
        filename = "results_%s.xlsx" % datetime.now().strftime("%Y%m%d_%H%M%S")
        if output_dir:
            output_file = os.path.join(output_dir, filename)
        else:
            output_file = filename
    # The primary output is always an .xlsx workbook; normalize any supplied
    # extension (e.g. OUTPUT_FILE=results.csv -> results.xlsx, out -> out.xlsx)
    # so config.output_file always ends .xlsx and json_path_for derives the
    # .json sibling from the same stem.
    output_file = _normalize_xlsx_path(output_file)

    # Search mode is fixed to "content": the tool always performs the deep scan
    # (fetch .xaml/project.json + .objects/**/.metadata, extract references, and
    # write the object-repository sheet + JSON report). Path-only mode has been
    # removed, and any SEARCH_MODE environment variable is intentionally ignored.
    search_mode = "content"

    # EXCLUDE_PATHS (design S6.3): env-only.
    #   unset        -> default set + dot-prefix rule on
    #   comma list   -> normalized names replace the set, dot-prefix stays on
    #   empty string -> empty set + dot-prefix rule off (exclusion disabled)
    raw_exclude = env.get("EXCLUDE_PATHS")
    if raw_exclude is None:
        exclude_names = set(DEFAULT_EXCLUDE_NAMES)
        exclude_dotfolders = True
    elif raw_exclude.strip() == "":
        exclude_names = set()
        exclude_dotfolders = False
    else:
        exclude_names = {
            _normalize_exclude_name(name)
            for name in raw_exclude.split(",")
            if name.strip()
        }
        exclude_dotfolders = True

    # INCLUDE_DOTFILES: allow-list of dot-file names (final segment only) that
    # the dot-prefix rule must not drop.
    #   unset        -> {".gitlab-ci.yml"}
    #   empty string -> allow-list disabled
    #   comma list   -> lower-cased, trimmed names replace the default
    raw_include = env.get("INCLUDE_DOTFILES")
    if raw_include is None:
        include_dotfiles = frozenset(DEFAULT_INCLUDE_DOTFILES)
    else:
        include_dotfiles = frozenset(
            name.strip().lower()
            for name in raw_include.split(",")
            if name.strip()
        )

    return Config(gitlab_url, token, group_id, search_input, max_threads,
                  output_file, search_mode=search_mode,
                  include_dotfiles=include_dotfiles,
                  exclude_names=exclude_names,
                  exclude_dotfolders=exclude_dotfolders,
                  search_input_raw=search_input_raw,
                  max_file_threads=max_file_threads)


def build_headers(token):
    """Build the request headers carrying the private token."""
    return {"PRIVATE-TOKEN": token}


# -------------------------------
# API CALLS
# -------------------------------
def _do_get(url, headers):
    """Perform a GET with a timeout and retry/backoff; return (status, bytes).

    Retries network errors and HTTP 429/5xx with exponential backoff. Does NOT
    retry 401/403 (auth) or 404 (not found): those are returned to the caller
    as (status, bytes) so each caller can apply its own policy (get_request
    raises on 404; get_raw_file maps 404 to _NOT_FOUND). Raises GitLabAPIError
    only on an unexpected HTTP status or after retries are exhausted. The token
    value is never logged (URLs/status only).
    """
    last_error = None

    for attempt in range(MAX_RETRIES):
        req = urllib.request.Request(url)
        for key, value in headers.items():
            req.add_header(key, value)

        try:
            response = urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT)
            return response.getcode(), response.read()

        except urllib.error.HTTPError as exc:
            status = exc.code
            if status in (401, 403, 404):
                # Non-retryable; hand back to the caller to apply its policy.
                return status, b""
            if status == 429 or 500 <= status <= 599:
                last_error = exc
                retry_after = exc.headers.get("Retry-After") if exc.headers \
                    else None
                wait = _backoff_seconds(attempt, retry_after)
                logger.warning("HTTP %d for %s; retrying in %.1fs "
                               "(attempt %d/%d)", status, url, wait,
                               attempt + 1, MAX_RETRIES)
                time.sleep(wait)
                continue
            raise GitLabAPIError(
                "Unexpected HTTP %d for %s" % (status, url)) from exc

        except (urllib.error.URLError, socket.timeout) as exc:
            last_error = exc
            wait = _backoff_seconds(attempt, None)
            logger.warning("Network error for %s (%s); retrying in %.1fs "
                           "(attempt %d/%d)", url, exc, wait,
                           attempt + 1, MAX_RETRIES)
            time.sleep(wait)
            continue

    raise GitLabAPIError(
        "Request to %s failed after %d attempts: %s"
        % (url, MAX_RETRIES, last_error))


def get_request(url, headers):
    """Perform a GET request returning parsed JSON (design S8.3).

    Reuses the shared _do_get retry/backoff loop. Raises GitLabAPIError on
    401/403 (auth) and 404 (not found) so a failed call is never mistaken for
    an empty result set (group/tree 404 still raises - preserved contract S11).
    The token value is never logged.
    """
    status, body = _do_get(url, headers)

    if status in (401, 403):
        raise GitLabAPIError(
            "Authentication/authorization failed (HTTP %d) for %s"
            % (status, url))
    if status == 404:
        raise GitLabAPIError(
            "Resource not found (HTTP 404) for %s" % url)

    try:
        return json.loads(body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise GitLabAPIError(
            "Invalid JSON in response from %s: %s" % (url, exc)) from exc


def get_raw_file(gitlab_url, project_id, file_path, ref, headers):
    """Fetch one file's raw content from the GitLab raw endpoint (design S8.3).

    GET {gitlab_url}/projects/{project_id}/repository/files/{enc}/raw?ref={ref}
    where enc = urllib.parse.quote(file_path, safe="") so every "/" -> "%2F".

    Returns the decoded UTF-8 text (str) on HTTP 200, or the module sentinel
    _NOT_FOUND on HTTP 404 (file or ref absent) so the caller can try the next
    ref candidate. 401/403 raise GitLabAPIError. Reuses _do_get so 404 is NOT
    retried; bytes are decoded with errors="replace" so a binary blob cannot
    crash decoding. The token is never logged.
    """
    enc = urllib.parse.quote(file_path, safe="")
    url = ("%s/projects/%s/repository/files/%s/raw?ref=%s"
           % (gitlab_url, project_id, enc,
              urllib.parse.quote(str(ref), safe="")))

    status, body = _do_get(url, headers)

    if status == 404:
        return _NOT_FOUND
    if status in (401, 403):
        raise GitLabAPIError(
            "Authentication/authorization failed (HTTP %d) for %s"
            % (status, url))
    return body.decode("utf-8", errors="replace")


def fetch_file_text(gitlab_url, project, file_path, headers):
    """Return the file's text on the first ref that has it, else None (S8.4).

    Builds a de-duplicated ref list from
    (project.default_branch, "main", "master") and tries each once. Returns the
    first text that is not _NOT_FOUND (a str, possibly ""), or None after every
    ref 404s. Worst case is len(refs) round-trips (<=3) because 404 is not
    retried.
    """
    refs = []
    for cand in (project.get("default_branch"), "main", "master"):
        if cand and cand not in refs:
            refs.append(cand)

    for ref in refs:
        text = get_raw_file(gitlab_url, project["id"], file_path, ref, headers)
        if text is not _NOT_FOUND:
            return text

    logger.debug("File not found on any ref %s: %s", refs, file_path)
    return None


def _backoff_seconds(attempt, retry_after):
    """Compute the backoff delay, honouring a Retry-After header if present."""
    if retry_after:
        try:
            return float(retry_after)
        except (TypeError, ValueError):
            pass
    return BACKOFF_BASE * (2 ** attempt)


def get_all_pages(url, headers):
    """Fetch every page of a paginated endpoint (100 per page)."""
    results = []
    page = 1

    while True:
        separator = "&" if "?" in url else "?"
        full_url = url + separator + "page=%d&per_page=100" % page
        data = get_request(full_url, headers)

        if not data:
            break

        results.extend(data)
        page += 1

    return results


# -------------------------------
# FETCH PROJECTS USING GROUP ID
# -------------------------------
def get_projects(group_id, gitlab_url, headers):
    """Fetch all projects in a group, including subgroups."""
    logger.info("Fetching projects for Group ID: %s", group_id)

    projects = get_all_pages(
        "%s/groups/%s/projects?include_subgroups=true" % (gitlab_url, group_id),
        headers,
    )

    if not projects:
        logger.warning("No projects found for group %s", group_id)

    logger.info("Total projects: %d", len(projects))

    return projects


# -------------------------------
# TOKENIZER (design S4.1-4.3)
# -------------------------------
def segment_path(path):
    """Split a repo path into non-empty '/'-delimited segments (design S4.1).

    Original case is preserved; matching lower-cases on compare.
    """
    return [seg for seg in path.split("/") if seg]


def tokenize_segment(segment):
    """Tokenize one path segment into word tokens (design S4.2-4.3).

    Phase A splits on any run of space/_/-/. ; phase B classifies each chunk:
    mixed alphanumeric runs (hashes/GUIDs) stay a single opaque token, pure
    digit runs are one token, and pure alphabetic runs are camelCase/acronym
    split via _ALPHA_TOKEN.
    """
    tokens = []
    for chunk in _DELIMS.split(segment):
        if not chunk:
            continue
        has_digit = bool(_HAS_DIGIT.search(chunk))
        has_alpha = bool(_HAS_ALPHA.search(chunk))
        if has_digit and has_alpha:
            # Opaque mixed alphanumeric run (hash/GUID/base64-like):
            # one non-decomposable token. No camelCase split inside.
            tokens.append(chunk)
        elif has_digit:
            tokens.append(chunk)          # pure digit run
        else:
            tokens.extend(_ALPHA_TOKEN.findall(chunk))  # pure alpha: camelCase
    return tokens


# -------------------------------
# EXCLUSION (design S6)
# -------------------------------
def _normalize_exclude_name(name):
    """Lower-case and strip a single leading dot (design S6.3 / NIT-3)."""
    name = name.strip().lower()
    if name.startswith("."):
        name = name[1:]
    return name


def _dot_excluded(seg, is_last, exclude_dotfolders, include_dotfiles):
    """Dot-prefix rule for one segment; include_dotfiles only lifts it for
    the final segment (the file name), case-insensitively."""
    if not (exclude_dotfolders and seg.startswith(".")):
        return False
    return not (is_last and seg.lower() in include_dotfiles)


def path_is_excluded(segments, exclude_names, exclude_dotfolders,
                     include_dotfiles=frozenset()):
    """Return True if any segment is excluded (design S6.2).

    A segment is excluded when its lower-cased, dot-stripped form is in
    exclude_names, or (when exclude_dotfolders is True) it starts with '.'.
    The final segment is exempt from the dot-prefix rule when its lower-cased
    name is in include_dotfiles; exclude_names still applies to it.
    """
    last = len(segments) - 1
    for i, seg in enumerate(segments):
        if _dot_excluded(seg, i == last, exclude_dotfolders, include_dotfiles):
            return True
        if _normalize_exclude_name(seg) in exclude_names:
            return True
    return False


# -------------------------------
# MATCHING (design S5, S7)
# -------------------------------
def _best_single_word_class(term, segments_tokens):
    """Best class (points, reason part) for a single-word term (design S5.1).

    segments_tokens is a list of (segment, tokens) for surviving segments.
    Precedence +10 > +5 > +2 > 0; returns (0, None) when nothing matches.
    """
    best_points = 0
    best_part = None
    for segment, tokens in segments_tokens:
        if term == segment.lower():
            # whole-segment exact: strongest, cannot be beaten.
            return 10, {
                "term": term,
                "relation": "equals segment",
                "matched": segment,
                "segment": segment,
            }
        points = 0
        part = None
        for tok in tokens:
            w = tok.lower()
            if term == w:
                points = 5
                part = {
                    "term": term,
                    "relation": "matched token",
                    "matched": tok,
                    "segment": segment,
                }
                break
            if term != w and (w.startswith(term) or w.endswith(term)):
                if points < 2:
                    points = 2
                    relation = ("prefix of token" if w.startswith(term)
                                else "suffix of token")
                    part = {
                        "term": term,
                        "relation": relation,
                        "matched": tok,
                        "segment": segment,
                    }
        if points > best_points:
            best_points = points
            best_part = part
    return best_points, best_part


def _consecutive_run_index(words, tokens):
    """Index where words appear as a consecutive sublist of tokens, else -1."""
    lw = [w.lower() for w in words]
    lt = [t.lower() for t in tokens]
    n = len(lw)
    for i in range(len(lt) - n + 1):
        if lt[i:i + n] == lw:
            return i
    return -1


def _best_multi_word_class(words, segments_tokens):
    """Best class (points, reason part) for a multi-word term (design S5.3).

    segments_tokens is the ordered list of (segment, tokens) for surviving
    (non-excluded) segments. Precedence +10 > +5 > 0.
    """
    term = " ".join(words)
    best_points = 0
    best_part = None
    # +10 whole-segment: a segment's tokens equal the term's words exactly.
    for segment, tokens in segments_tokens:
        if [t.lower() for t in tokens] == [w.lower() for w in words]:
            return 10, {
                "term": term,
                "relation": "equals segment",
                "matched": segment,
                "segment": segment,
            }
    # +5 consecutive run within one segment.
    for segment, tokens in segments_tokens:
        idx = _consecutive_run_index(words, tokens)
        if idx >= 0:
            matched = tokens[idx:idx + len(words)]
            best_points = 5
            best_part = {
                "term": term,
                "relation": "matched tokens",
                "matched": matched,
                "segment": segment,
            }
            return best_points, best_part
    # +5 consecutive run across an adjacent non-excluded pair (bounded to 2).
    for i in range(len(segments_tokens) - 1):
        seg_a, tok_a = segments_tokens[i]
        seg_b, tok_b = segments_tokens[i + 1]
        combined = tok_a + tok_b
        idx = _consecutive_run_index(words, combined)
        if idx >= 0:
            matched = combined[idx:idx + len(words)]
            return 5, {
                "term": term,
                "relation": "matched tokens across",
                "matched": matched,
                "segment_a": seg_a,
                "segment_b": seg_b,
            }
    return best_points, best_part


def smart_match(search_input, path):
    """Score a path against comma-separated terms (design S5, S7.3).

    Returns (score, reason_parts) where reason_parts is a list of structured
    dicts describing each contributing term's best match. Honors exclusion via
    the module default set + dot-prefix rule.
    """
    return _smart_match(search_input, path, set(DEFAULT_EXCLUDE_NAMES), True)


def _smart_match(search_input, path, exclude_names, exclude_dotfolders,
                 include_dotfiles=frozenset()):
    """Core scorer parameterized by the exclusion configuration."""
    terms = [t.strip().lower() for t in search_input.split(",") if t.strip()]

    segments = segment_path(path)
    if path_is_excluded(segments, exclude_names, exclude_dotfolders,
                        include_dotfiles):
        return 0, []

    # Keep only surviving (non-excluded) segments, in order.
    last = len(segments) - 1
    surviving = [
        seg for i, seg in enumerate(segments)
        if not (
            _dot_excluded(seg, i == last, exclude_dotfolders, include_dotfiles)
            or _normalize_exclude_name(seg) in exclude_names
        )
    ]
    segments_tokens = [(seg, tokenize_segment(seg)) for seg in surviving]

    score = 0
    reason_parts = []
    for term in terms:
        words = tokenize_segment(term)
        if len(words) >= 2:
            points, part = _best_multi_word_class(words, segments_tokens)
        else:
            points, part = _best_single_word_class(term, segments_tokens)
        if points > 0:
            score += points
            if part is not None:
                reason_parts.append(part)

    return score, reason_parts


def smart_match_score(search_input, target):
    """Thin wrapper returning only the integer score (design S7.3).

    Signature preserved for existing callers; exclusion uses the module
    default set + dot-prefix rule.
    """
    score, _ = smart_match(search_input, target)
    return score


def _render_path_clause(part):
    """Render ONE path reason part into its Match Reason clause (S7.1)."""
    relation = part["relation"]
    term = part["term"]
    if relation == "matched tokens across":
        toks = ",".join("'%s'" % t for t in part["matched"])
        return ("term '%s' matched tokens %s across segments '%s'/'%s'"
                % (term, toks, part["segment_a"], part["segment_b"]))
    if relation == "matched tokens":
        toks = ",".join("'%s'" % t for t in part["matched"])
        return ("term '%s' matched tokens %s in segment '%s'"
                % (term, toks, part["segment"]))
    return ("term '%s' %s '%s' in segment '%s'"
            % (term, relation, part["matched"], part["segment"]))


def _path_part_context(part):
    """Matched path segment text for one reason part ('A/B' when across)."""
    if part["relation"] == "matched tokens across":
        return "%s/%s" % (part["segment_a"], part["segment_b"])
    return part["segment"]


def _build_path_rows(reason_parts):
    """One `path` row per matched term, with its own term/context/reason."""
    return [{
        "match_type": "path",
        "matched_term": part["term"],
        "matched_context": _path_part_context(part),
        "match_reason": _render_path_clause(part),
    } for part in reason_parts]


def render_match_reason(reason_parts):
    """Render structured reason parts into one Match Reason string (S7.1)."""
    return "; ".join(_render_path_clause(p) for p in reason_parts)


def render_content_match_reason(rows):
    """Render content-only hits into one de-duplicated Match Reason string.

    Used when the path did not match any term so there are no path reason
    parts, but the file's CONTENT did. Builds one clause per distinct content
    row as "term '<matched_term>' matched <match_type> '<matched_context>'",
    drops identical clauses while preserving first-seen order, and joins them
    with "; " (same single-quote/join style as render_match_reason). Rows whose
    match_type is "path" are skipped; the match type is lower-cased in the
    clause (e.g. "activity reference").
    """
    clauses = []
    seen = set()
    for row in rows:
        if row.get("match_type") == "path":
            continue
        clause = ("term '%s' matched %s '%s'"
                  % (row["matched_term"], row["match_type"].lower(),
                     row["matched_context"]))
        if clause not in seen:
            seen.add(clause)
            clauses.append(clause)
    return "; ".join(clauses)


# -------------------------------
# XAML STRUCTURED EXTRACTION (design S8.6)
# -------------------------------
# Tolerant regexes for the ParseError fallback (design S8.6).
_RE_WORKFLOW_FILE = re.compile(r'WorkflowFileName\s*=\s*"([^"]*)"')
_RE_SELECTOR = re.compile(r'Selector\s*=\s*"([^"]*)"')
_RE_FILEPATH = re.compile(r"FilePath\s*=\s*'([^']*)'")
_RE_DISPLAY_NAME = re.compile(r'DisplayName\s*=\s*"([^"]*)"')
_RE_NAME = re.compile(r'Name\s*=\s*"([^"]*)"')
_RE_CUSTOM_ACTIVITY = re.compile(r"<(?:\w+:)?(TA_\w+)")

# XAML extraction report keys that are always present (design S9.2).
_REPORT_ARRAY_KEYS = (
    "invoked_workflows", "selectors", "display_names",
    "arguments", "activities", "text_snippets",
)


def _local_name(tag):
    """Strip any {namespace} prefix from an ElementTree tag/attribute key."""
    if tag and tag[0] == "{":
        return tag.split("}", 1)[1]
    return tag


def _empty_refs():
    """Return a fresh extraction dict with every array key present (S9.2)."""
    return {key: [] for key in _REPORT_ARRAY_KEYS}


def extract_xaml_refs(text):
    """Extract structured UiPath references from XAML text (design S8.6).

    Parses with ElementTree and matches on namespace-stripped LOCAL names.
    Returns a dict with every array key always present (empty list if none).
    On ParseError logs a WARNING and falls back to tolerant regex extraction
    over the raw text, populating the same dict shape (arrays may be partial).
    """
    refs = _empty_refs()

    # Normalize the leading bytes before XML parsing. UiPath/Studio content can
    # arrive with a UTF-8 BOM (decoded to a leading U+FEFF), a mis-decoded BOM
    # (the three chars U+00EF U+00BB U+00BF when bytes were read as latin-1),
    # and/or leading whitespace/newlines before the root element. Any of these
    # make ElementTree fail at "line 1, column 0", forcing the regex fallback
    # and losing the structured extraction. Strip them so well-formed XAML
    # parses as XML.
    if isinstance(text, str):
        if text[:1] == "\ufeff":
            text = text[1:]
        elif text[:3] == "\u00ef\u00bb\u00bf":  # BOM mis-decoded as latin-1
            text = text[3:]
        text = text.lstrip("\ufeff\r\n\t ")

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        # Log a short, safe preview of the leading characters so a persistent
        # parse failure can be diagnosed from the job log without guessing.
        preview = repr(text[:60]) if isinstance(text, str) else "<non-str>"
        logger.warning("Falling back to text scan for XAML: %s (starts: %s)",
                       exc, preview)
        return _extract_xaml_refs_regex(text, refs)

    for elem in root.iter():
        local = _local_name(elem.tag)
        # Namespace-stripped attribute map for this element.
        attrs = {_local_name(k): v for k, v in elem.attrib.items()}

        if local == "InvokeWorkflowFile" and "WorkflowFileName" in attrs:
            refs["invoked_workflows"].append(attrs["WorkflowFileName"])

        if local == "TargetApp":
            selector = attrs.get("Selector", "")
            file_path = attrs.get("FilePath", "")
            if selector or file_path:
                refs["selectors"].append(
                    {"selector": selector, "file_path": file_path})

        if "DisplayName" in attrs:
            refs["display_names"].append(attrs["DisplayName"])

        if local == "Property" and "Name" in attrs:
            type_val = attrs.get("Type", "")
            if "InArgument" in type_val or "OutArgument" in type_val:
                refs["arguments"].append(attrs["Name"])

        if local == "Variable" and "Name" in attrs:
            refs["arguments"].append(attrs["Name"])

        if local in ("InArgument", "OutArgument") and "Key" in attrs:
            refs["arguments"].append(attrs["Key"])

        if local.startswith("TA_"):
            refs["activities"].append(local)

        if local == "Annotation.AnnotationText" and elem.text:
            refs["text_snippets"].append(elem.text.strip())

        if local == "LogMessage" and "Message" in attrs:
            refs["text_snippets"].append(attrs["Message"])

    return refs


def _extract_xaml_refs_regex(text, refs):
    """Tolerant regex fallback for malformed XAML (design S8.6)."""
    refs["invoked_workflows"].extend(_RE_WORKFLOW_FILE.findall(text))
    for selector in _RE_SELECTOR.findall(text):
        refs["selectors"].append({"selector": selector, "file_path": ""})
    for file_path in _RE_FILEPATH.findall(text):
        refs["selectors"].append({"selector": "", "file_path": file_path})
    refs["display_names"].extend(_RE_DISPLAY_NAME.findall(text))
    refs["arguments"].extend(_RE_NAME.findall(text))
    refs["activities"].extend(_RE_CUSTOM_ACTIVITY.findall(text))
    return refs


# -------------------------------
# JSON REPORT (design S9)
# -------------------------------
def _normalize_xlsx_path(path):
    """Replace any extension on the resolved output path with '.xlsx'.

    results.csv -> results.xlsx; out -> out.xlsx; report.xlsx -> unchanged.
    Applied in load_config so config.output_file always ends '.xlsx'.
    """
    return os.path.splitext(path)[0] + ".xlsx"


def json_path_for(output_file):
    """Derive the JSON report path from the resolved .xlsx path (design S9.1)."""
    root, _ext = os.path.splitext(output_file)
    return root + ".json"


def write_json(report_objs, json_path):
    """Write the content-mode JSON report (design S9.2).

    report_objs is the list of per-file report objects, already ordered by
    descending score. Writes nothing and returns None when the list is empty
    (path mode produces no JSON).
    """
    if not report_objs:
        return None

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(report_objs, f, indent=2)

    logger.info("Saved JSON report: %s", json_path)
    return json_path


# -------------------------------
# CONTENT-MODE MATCHING (design S8.5, S8.7)
# -------------------------------
# Scoring match types and the extraction fields they draw their values from
# (design S8.6/S8.7). Each value is matched with the Tier-1 token rules.
_CONTENT_SCORE_FIELDS = (
    ("invoked-workflow", "invoked_workflows"),
    ("selector", "selectors"),
    ("Activity Reference", "display_names"),
    ("Activity Reference", "activities"),
    ("argument", "arguments"),
)


def _match_value(term, words, value):
    """Return (points, None) for one term against one extracted value (S8.5).

    Treats the value as a single segment and reuses the Tier-1 single-/multi-
    word class rules (no exclusion applies to content values).
    """
    tokens = tokenize_segment(value)
    segments_tokens = [(value, tokens)]
    if len(words) >= 2:
        points, _ = _best_multi_word_class(words, segments_tokens)
    else:
        points, _ = _best_single_word_class(term, segments_tokens)
    return points


def _iter_content_values(refs, match_type, field):
    """Yield (value_for_matching, context_string) pairs for a scoring field."""
    for item in refs.get(field, []):
        if field == "selectors":
            # Selector object: match against selector + file_path text.
            selector = item.get("selector", "")
            file_path = item.get("file_path", "")
            value = (selector + " " + file_path).strip()
            context = selector or file_path
            yield value, context
        else:
            yield item, item


def _classify_activity(term, words, file_path):
    """'Activity' when the term matches the file's own basename, else
    'Activity Reference' (also the default when file_path is unknown)."""
    if file_path:
        base = file_path.replace("\\", "/").rsplit("/", 1)[-1]
        if _match_value(term, words, base) > 0:
            return "Activity"
    return "Activity Reference"


def _classify_invoked(term, words, value):
    """'invoked-workflow' when the term matches the invoked file's basename
    (wins when both match), else 'invoked-workflow-path' (folder segments).

    The value is normalized (backslash -> slash) for classification only; the
    row's Matched Context stays the stored value.
    """
    norm = value.replace("\\", "/")
    if "/" in norm:
        folder, base = norm.rsplit("/", 1)
    else:
        folder, base = "", norm
    if _match_value(term, words, base) > 0:
        return "invoked-workflow"
    for seg in folder.split("/"):
        if seg and _match_value(term, words, seg) > 0:
            return "invoked-workflow-path"
    # Whole value matched but neither part alone did (e.g. a multi-word term
    # spanning the folder/file boundary): fall back on whether a folder exists.
    return "invoked-workflow-path" if folder else "invoked-workflow"


def score_content(terms, refs, path_score, file_path=None):
    """Compute file total and CSV rows from extracted refs (design S8.7).

    For each term the content bonus is the max single (term, match_type) class,
    capped at +5, so a term contributes at most +5 of content bonus regardless
    of how many match types/values it hits. Returns
    (total_score, rows, matched_terms) where rows is one entry per distinct
    (match_type, matched_term, matched_context) that matched.

    Display-name/activity hits are labelled 'Activity' when the term matches
    the file's own basename (file_path) and 'Activity Reference' otherwise;
    invoked-workflow hits are 'invoked-workflow' (basename match) or
    'invoked-workflow-path' (folder-only match). Labels never affect points.
    """
    total_bonus = 0
    rows = []
    matched_terms = []
    seen_rows = set()

    for term in terms:
        words = tokenize_segment(term)
        term_best = 0
        term_matched = False
        for match_type, field in _CONTENT_SCORE_FIELDS:
            for value, context in _iter_content_values(refs, match_type, field):
                points = _match_value(term, words, value)
                if points <= 0:
                    continue
                term_matched = True
                if points > term_best:
                    term_best = points
                row_type = match_type
                if field in ("display_names", "activities"):
                    row_type = _classify_activity(term, words, file_path)
                elif field == "invoked_workflows":
                    row_type = _classify_invoked(term, words, value)
                key = (row_type, term, context)
                if key not in seen_rows:
                    seen_rows.add(key)
                    rows.append({
                        "match_type": row_type,
                        "matched_term": term,
                        "matched_context": context,
                        # Per-row reason describing THIS row's own hit, so the
                        # Match Reason column always agrees with the row's
                        # Matched Term / Match Type (design: per-row reason).
                        "match_reason": ("term '%s' matched %s '%s'"
                                         % (term, row_type.lower(), context)),
                    })
        if term_matched:
            if term not in matched_terms:
                matched_terms.append(term)
            total_bonus += min(term_best, 5)

    return path_score + total_bonus, rows, matched_terms


# -------------------------------
# OBJECT REPOSITORY MATCHING (content mode only)
# -------------------------------
# UiPath stores the Object Repository under `.objects/` as a tree of
# hash-named folders; the friendly name of each node lives in a `.metadata`
# JSON file inside the folder (NOT in the folder name). The node Type order is
# Library -> App -> AppVersion -> Screen -> Element(s), where Elements can nest
# to arbitrary depth. The tree is rebuilt from each node's Reference/ParentRef
# (authoritative), not from folder nesting. Library and AppVersion carry no
# business-meaningful name, so they are dropped from the displayed chain,
# leaving App->Screen->Element.
_OBJECT_REPO_DROP_TYPES = frozenset({"Library", "AppVersion"})
# Documented fallback for the CSV File Path column when a matched node's
# `.objects` folder path is somehow unavailable (in practice the dirname of the
# `.metadata` blob is always known, so this is a safety net only).
_OBJECT_REPO_PLACEHOLDER = "<object-repository>"
# Chain-walk safety cap against a corrupt ParentRef cycle.
_OBJECT_REPO_MAX_DEPTH = 64


def _is_object_repo_metadata(path):
    """True iff `path` is a `.objects/**/.metadata` blob (narrow re-admission).

    The ordinary candidate/exclusion path drops everything under `.objects`;
    object-repository collection is a SEPARATE pass that re-admits ONLY blobs
    whose basename is exactly `.metadata` and whose path contains a literal
    `.objects` segment. Nothing else under `.objects` (`.type`, `.data`,
    `.images`, `.design`, hash leaf blobs) is re-admitted.
    """
    segments = segment_path(path)
    if not segments or segments[-1] != ".metadata":
        return False
    return ".objects" in segments


def parse_object_repo_metadata(text):
    """Parse one `.metadata` JSON string defensively (friendly-name source).

    Returns a dict with Name/Type/Reference/ParentRef (missing keys default to
    None/"") on success, or None when the text is not valid JSON / not an
    object. The caller logs and skips on None so a malformed file never aborts
    the project.
    """
    try:
        # UiPath writes `.metadata` as UTF-8 with a BOM; strip a leading BOM so
        # json.loads does not choke on it.
        if isinstance(text, str) and text[:1] == "\ufeff":
            text = text[1:]
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {
        "name": data.get("Name"),
        "type": data.get("Type", ""),
        "reference": data.get("Reference"),
        "parentRef": data.get("ParentRef"),
    }


def build_object_repo_tree(nodes):
    """Index parsed nodes by Reference (design: tree by Reference/ParentRef).

    `nodes` is a list of dicts shaped like `parse_object_repo_metadata` output,
    each augmented with a `folder_path`. Nodes without a Reference (the Library
    root) are skipped. Returns `{reference: {name, type, parentRef,
    folder_path}}`.
    """
    by_ref = {}
    for node in nodes:
        ref = node.get("reference")
        if not ref:
            continue
        by_ref[ref] = {
            "name": node.get("name"),
            "type": node.get("type", ""),
            "parentRef": node.get("parentRef"),
            "folder_path": node.get("folder_path", ""),
        }
    return by_ref


def object_repo_chain(reference, by_ref):
    """Return the root-first display chain of names for a node.

    Walks `parentRef` from the node up to the App root, collecting each node's
    (name, type), then drops Library/AppVersion nodes and reverses to root
    first. Guards against cycles and missing parents with a visited set and a
    depth cap. Returns a list of friendly names (App..matched node).
    """
    chain = []
    seen = set()
    ref = reference
    depth = 0
    while ref and ref in by_ref and ref not in seen and depth < \
            _OBJECT_REPO_MAX_DEPTH:
        seen.add(ref)
        node = by_ref[ref]
        if node.get("type") not in _OBJECT_REPO_DROP_TYPES and node.get("name"):
            chain.append(node["name"])
        ref = node.get("parentRef")
        depth += 1
    chain.reverse()
    return chain


def _object_repo_terms(search_input_raw):
    """Build the (display_term, lower_term, words) list for OR matching.

    Terms are split on commas from the ORIGINAL-case search string so a
    camelCase term keeps its word boundaries (e.g. "BusinessPartner" ->
    [Business, Partner]); matching itself stays case-insensitive because the
    class functions lower-case on compare. `display_term` is the lower-cased
    term reported in CSV/JSON (consistent with path/content rows); `words` is
    the camelCase-aware tokenization used for multi-word detection.
    """
    terms = []
    for raw in search_input_raw.split(","):
        raw = raw.strip()
        if not raw:
            continue
        words = tokenize_segment(raw)
        terms.append((raw.lower(), words))
    return terms


def match_object_repo_node(terms, name):
    """Return [(display_term, points), ...] for every term matching the Name.

    `terms` is the output of `_object_repo_terms`: (display_term, words).
    Friendly-name-only: the node `Name` is treated as a single segment and the
    existing Tier-1 token/segment class rules are reused (whole-segment +10 /
    whole-token +5 / prefix-suffix +2). Only terms with points > 0 are kept.
    """
    if not name:
        return []
    segments_tokens = [(name, tokenize_segment(name))]
    hits = []
    for display_term, words in terms:
        if len(words) >= 2:
            points, _ = _best_multi_word_class(words, segments_tokens)
        else:
            points, _ = _best_single_word_class(display_term, segments_tokens)
        if points > 0:
            hits.append((display_term, points))
    return hits


def collect_object_repo_matches(project, name, pid, repo_path, files, config,
                                headers):
    """Scan `.objects/**/.metadata` and build object-repository result records.

    Content-mode only. Selects the `.metadata` blobs from the already-listed
    tree, fetches each via `fetch_file_text` (default-branch fallback,
    per-file 404 skip), parses defensively (malformed files skipped with a
    warning), rebuilds the tree by Reference/ParentRef, and emits ONE result
    record per (matched node, hitting term). Returns a list of result records
    shaped like the content-mode records (so they flow through write_xlsx /
    write_json unchanged).
    """
    terms = _object_repo_terms(config.search_input_raw)
    if not terms:
        return []

    metadata_paths = [
        f.get("path", "") for f in files
        if f.get("type") == "blob" and _is_object_repo_metadata(f.get("path", ""))
    ]
    if not metadata_paths:
        return []

    default_branch = project.get("default_branch", "")

    # Bounded-concurrency fetch of each .metadata blob (same pattern as the
    # content fetch), honoring config.max_file_threads. A per-file 404 on every
    # ref -> None -> skip; a GitLabAPIError is logged and the project continues.
    nodes = []
    with ThreadPoolExecutor(
            max_workers=max(1, config.max_file_threads)) as executor:
        future_to_path = {
            executor.submit(fetch_file_text, config.gitlab_url, project,
                            path, headers): path
            for path in metadata_paths
        }
        for future in as_completed(future_to_path):
            path = future_to_path[future]
            try:
                text = future.result()
            except GitLabAPIError as exc:
                logger.warning("Skipping object-repository metadata %s in "
                               "%s: %s", path, name, exc)
                continue
            if text is None:
                continue
            node = parse_object_repo_metadata(text)
            if node is None:
                logger.warning("Skipping malformed object-repository "
                               "metadata %s in %s", path, name)
                continue
            # Folder path = dirname of the .metadata blob, prefixed with the
            # project's path_with_namespace like every other row.
            folder = path.rsplit("/", 1)[0] if "/" in path else ""
            node["folder_path"] = (repo_path + "/" + folder
                                   if repo_path and folder
                                   else (folder or repo_path))
            nodes.append(node)

    by_ref = build_object_repo_tree(nodes)
    if not by_ref:
        return []

    records = []
    seen = set()
    for ref, node in by_ref.items():
        hits = match_object_repo_node(terms, node.get("name"))
        if not hits:
            continue
        chain = object_repo_chain(ref, by_ref)
        if not chain:
            continue
        chain_display = "->".join(chain)
        node_name = node.get("name")
        node_type = node.get("type", "")
        folder_path = node.get("folder_path") or _OBJECT_REPO_PLACEHOLDER
        for term, points in hits:
            key = (ref, term)
            if key in seen:
                continue
            seen.add(key)
            report = {
                "project": name,
                "file_path": folder_path,
                "score": points,
                "default_branch": default_branch,
                "object_repository": [{
                    "term": term,
                    "chain": list(chain),
                    "chain_display": chain_display,
                    "node_name": node_name,
                    "node_type": node_type,
                }],
            }
            records.append({
                "project": name,
                "score": points,
                "file_path": folder_path,
                "match_reason": "object-repository match: %s" % chain_display,
                "rows": [{
                    "match_type": "object-repository",
                    "matched_term": term,
                    "matched_context": chain_display,
                    "node_name": node_name,
                    "node_type": node_type,
                }],
                "report": report,
            })
    return records


# -------------------------------
# PROCESS PROJECT
# -------------------------------
def process_project(project, index, total, config, headers, results, lock):
    """Scan one project's repository tree and record scored matches."""
    name = project.get("name")
    pid = project.get("id")
    repo_path = project.get("path_with_namespace", "")

    logger.info("Processing (%d/%d): %s", index + 1, total, name)

    try:
        files = get_all_pages(
            "%s/projects/%s/repository/tree?recursive=true"
            % (config.gitlab_url, pid),
            headers,
        )
    except GitLabAPIError as exc:
        # An empty or inaccessible repo (e.g. no default branch) returns 404
        # for its tree. Skip this single project rather than aborting the run.
        logger.warning("Skipping project %s (id %s): %s", name, pid, exc)
        return

    if not files:
        return

    if config.search_mode == "content":
        _process_project_content(
            project, name, pid, repo_path, files, config, headers,
            results, lock)
        return

    for f in files:
        if f.get("type") != "blob":
            continue

        path = f.get("path", "")
        if _is_junk_artifact(path):
            # Drop Zone.Identifier markers and UiPath auto-generated sidecars (.xaml.json metadata,
            # .xaml.svg thumbnail) that mirror every .xaml and only add
            # duplicate rows.
            continue

        score, reason_parts = _smart_match(
            config.search_input, path,
            config.exclude_names, config.exclude_dotfolders,
            config.include_dotfiles)

        if score > 0:
            full_path = repo_path + "/" + path if repo_path else path
            path_rows = _build_path_rows(reason_parts)
            with lock:
                results.append({
                    "project": name,
                    "score": _record_score(path_rows),
                    "file_path": full_path,
                    "match_reason": render_match_reason(reason_parts),
                    "rows": path_rows,
                    "report": None,
                })


_UIPATH_SIDECAR_SUFFIXES = (".xaml.json", ".xaml.svg")


def _is_uipath_sidecar(path):
    """True for UiPath auto-generated sidecars that mirror a .xaml file.

    Studio writes a `<name>.xaml.json` (metadata) and `<name>.xaml.svg`
    (thumbnail) next to every `<name>.xaml`. These only duplicate the match
    already produced by the real .xaml, so they are dropped. Plain `.json`
    (e.g. project.json, test-data sheets) and `.svg` files are NOT affected.
    """
    base = path.rsplit("/", 1)[-1].lower()
    return base.endswith(_UIPATH_SIDECAR_SUFFIXES)


_ZONE_ID_SUFFIX = "zone.identifier"


def _is_zone_identifier(path):
    """True for Windows NTFS `Zone.Identifier` download-marker files.

    Rule: the lower-cased basename ends with "zone.identifier" AND the
    character right before that suffix is not an ASCII letter or digit (so
    ':' , U+F03A, '_' , '.' etc. match; 'myzone.identifier' does not). A
    basename that is exactly "zone.identifier" is also a marker.
    """
    base = path.rsplit("/", 1)[-1].lower()
    if not base.endswith(_ZONE_ID_SUFFIX):
        return False
    head = base[:-len(_ZONE_ID_SUFFIX)]
    if not head:
        return True
    ch = head[-1]
    return not (ch.isascii() and ch.isalnum())


def _is_junk_artifact(path):
    """True for files always dropped: UiPath sidecars or Zone.Identifier markers."""
    return _is_uipath_sidecar(path) or _is_zone_identifier(path)


def _is_candidate(path):
    """Content-mode candidate filter: *.xaml (any case) or project.json (S8.2)."""
    base = path.rsplit("/", 1)[-1].lower()
    return base.endswith(".xaml") or base == "project.json"


def _process_project_content(project, name, pid, repo_path, files, config,
                             headers, results, lock):
    """Content-mode scan for one project (design S8.2, S8.5-8.7)."""
    terms = [t.strip().lower()
             for t in config.search_input.split(",") if t.strip()]
    default_branch = project.get("default_branch", "")

    def _path_only_record(path):
        """Append a path-only record (no content, no report) if path matched."""
        path_score, reason_parts = path_info[path]
        if path_score <= 0:
            return
        full_path = repo_path + "/" + path if repo_path else path
        path_rows = _build_path_rows(reason_parts)
        with lock:
            results.append({
                "project": name,
                "score": _record_score(path_rows),
                "file_path": full_path,
                "match_reason": render_match_reason(reason_parts),
                "rows": path_rows,
                "report": None,
            })

    # Stage 2: drop sidecars, apply S6 exclusion and path-match EVERY remaining
    # blob; only .xaml / project.json candidates are later fetched for content.
    candidates = []
    path_info = {}
    for f in files:
        if f.get("type") != "blob":
            continue
        path = f.get("path", "")
        if _is_junk_artifact(path):
            continue
        segments = segment_path(path)
        if path_is_excluded(segments, config.exclude_names,
                            config.exclude_dotfolders,
                            config.include_dotfiles):
            continue
        path_info[path] = _smart_match(
            config.search_input, path,
            config.exclude_names, config.exclude_dotfolders,
            config.include_dotfiles)
        if _is_candidate(path):
            candidates.append(path)
        else:
            _path_only_record(path)

    # Bounded-concurrency content fetch honoring config.max_file_threads.
    # Skipped when there are no .xaml/project.json candidates, but the object-
    # repository pass below still runs so a project that has ONLY an Object
    # Repository is not missed.
    with ThreadPoolExecutor(
            max_workers=max(1, config.max_file_threads)) as executor:
        future_to_path = {
            executor.submit(fetch_file_text, config.gitlab_url, project,
                            path, headers): path
            for path in candidates
        }
        for future in as_completed(future_to_path):
            path = future_to_path[future]
            try:
                text = future.result()
            except GitLabAPIError as exc:
                logger.warning("Skipping file %s in %s: %s", path, name, exc)
                _path_only_record(path)
                continue
            if text is None:
                # Per-file 404 on every ref: no content, but a path match
                # still yields its path rows (S11).
                _path_only_record(path)
                continue

            # Only .xaml files are XML; project.json is JSON and must NOT go
            # through the XML parser (it would always fail and log a spurious
            # "invalid token" fallback warning). Structured ref extraction only
            # applies to .xaml; for project.json use an empty ref set so the
            # file still contributes a path-based match if its path matches.
            if path.lower().endswith(".xaml"):
                refs = extract_xaml_refs(text)
            else:
                refs = _empty_refs()

            # Path score combines with the content bonus (S8.7).
            path_score, reason_parts = path_info[path]
            total, content_rows, matched_terms = score_content(
                terms, refs, path_score, file_path=path)

            if not content_rows and path_score <= 0:
                continue

            full_path = repo_path + "/" + path if repo_path else path
            path_reason = render_match_reason(reason_parts) if reason_parts \
                else ""
            # Per-term path rows come first, then the content rows. Every row
            # carries its own per-row reason.
            rows = _build_path_rows(reason_parts) + content_rows

            # Record-level Match Reason (fallback for any row without its own):
            # the path reason when the path matched, else a summary of the
            # content hits, else empty.
            if path_reason:
                match_reason = path_reason
            elif content_rows:
                match_reason = render_content_match_reason(content_rows)
            else:
                match_reason = ""

            # Record/JSON score = highest static score among this file's
            # Sheet 1 rows (internal tiers only decided that a match exists).
            record_score = _record_score(rows)
            report = {
                "project": name,
                "file_path": full_path,
                "score": record_score,
                "default_branch": default_branch,
                "matched_terms": matched_terms,
            }
            for key in _REPORT_ARRAY_KEYS:
                report[key] = refs.get(key, [])

            with lock:
                results.append({
                    "project": name,
                    "score": record_score,
                    "file_path": full_path,
                    "match_reason": match_reason,
                    "rows": rows,
                    "report": report,
                })

    # Object-repository pass (content mode only, additive and independent of
    # the candidate/exclusion path above). Scans `.objects/**/.metadata` and
    # emits object-repository rows for every matched node.
    object_repo_records = collect_object_repo_matches(
        project, name, pid, repo_path, files, config, headers)
    if object_repo_records:
        with lock:
            results.extend(object_repo_records)


# -------------------------------
# MAIN SEARCH
# -------------------------------
def run_search(config):
    """Run the full search and return scored results sorted high to low."""
    headers = build_headers(config.token)
    results = []
    lock = threading.Lock()

    projects = get_projects(config.group_id, config.gitlab_url, headers)
    total = len(projects)

    with ThreadPoolExecutor(
            max_workers=max(1, config.max_threads)) as executor:
        futures = [
            executor.submit(process_project, project, i, total,
                            config, headers, results, lock)
            for i, project in enumerate(projects)
        ]
        for future in futures:
            # process_project handles per-project API errors internally, so a
            # worker should not normally raise. Guard anyway: an unexpected
            # per-project failure is logged and skipped so it cannot abort the
            # whole scan and discard results already collected.
            try:
                future.result()
            except GitLabAPIError as exc:
                logger.warning("Skipping project after API error: %s", exc)

    results.sort(key=lambda x: x["score"], reverse=True)

    return results


# -------------------------------
# XLSX EXPORT (stdlib only)
# -------------------------------
# A .xlsx is a ZIP of OOXML SpreadsheetML XML parts. We build a minimal VALID
# workbook by hand with only the standard library (zipfile + string-built XML)
# so the tool has zero third-party dependencies (no openpyxl/XlsxWriter).
#
# Part layout (inline strings, NO sharedStrings.xml, NO styles.xml): text
# cells use t="inlineStr" with <is><t xml:space="preserve">...</t></is>; the
# Score column is a bare numeric cell (no t attribute). Fewer parts means
# fewer ways to trigger a "needs repair" prompt in Excel/LibreOffice.
_XLSX_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

_XLSX_CONTENT_TYPES = _XLSX_DECL + (
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/'
    'content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-'
    'package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.'
    'openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '<Override PartName="/xl/worksheets/sheet3.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '</Types>')

_XLSX_RELS = _XLSX_DECL + (
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
    'relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/officeDocument" '
    'Target="xl/workbook.xml"/>'
    '</Relationships>')

_XLSX_WORKBOOK_RELS = _XLSX_DECL + (
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
    'relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/worksheet" '
    'Target="worksheets/sheet1.xml"/>'
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/worksheet" '
    'Target="worksheets/sheet2.xml"/>'
    '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/worksheet" '
    'Target="worksheets/sheet3.xml"/>'
    '</Relationships>')

# Sheet names, exactly as required (note the lowercase 'object').
_SHEET1_NAME = "Xaml Results"
_SHEET2_NAME = "object Repo Results"
_SHEET3_NAME = "Results Guide"
_SHEET1_HEADER = [
    "Project", "Score", "File Path", "Match Reason",
    "Match Type", "Matched Term", "Matched Context",
]
_SHEET2_HEADER = [
    "Project", "Matched Term", "Object Chain",
    "Node Name", "Node Type",
]
# Index of the numeric Score column in each header (written as a number cell).
# Sheet 2 has no Score column (its 10/5 values carried no useful meaning).
_SHEET1_SCORE_COL = 1
_SHEET2_SCORE_COL = None


def _xlsx_escape(text):
    """XML-escape a text value for an inline-string cell (& < > and quotes)."""
    return _xml_escape(str(text), {'"': "&quot;", "'": "&apos;"})


def _xlsx_col_ref(index):
    """0-based column index -> spreadsheet column letters (0->A, 26->AA)."""
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def _xlsx_cell(col_index, row_index, value, is_number):
    """Render one <c> cell; numeric cells omit t and carry a bare <v>."""
    ref = "%s%d" % (_xlsx_col_ref(col_index), row_index)
    if is_number:
        return '<c r="%s"><v>%s</v></c>' % (ref, _xlsx_escape(value))
    return ('<c r="%s" t="inlineStr"><is><t xml:space="preserve">%s</t></is>'
            '</c>' % (ref, _xlsx_escape(value)))


def _xlsx_sheet_xml(header, data_rows, number_col):
    """Build one worksheet XML part.

    header is the list of column titles; data_rows is a list of row value
    lists (already string/number values). number_col is the 0-based index of
    the column to emit as a numeric cell (its value is validated per row and
    falls back to an inline string if not an int).
    """
    rows_xml = []

    header_cells = "".join(
        _xlsx_cell(c, 1, title, False) for c, title in enumerate(header))
    rows_xml.append('<row r="1">%s</row>' % header_cells)

    for i, values in enumerate(data_rows):
        r = i + 2
        cells = []
        for c, value in enumerate(values):
            is_num = (c == number_col and isinstance(value, int)
                      and not isinstance(value, bool))
            cells.append(_xlsx_cell(c, r, value, is_num))
        rows_xml.append('<row r="%d">%s</row>' % (r, "".join(cells)))

    return _XLSX_DECL + (
        '<worksheet xmlns="http://schemas.openxmlformats.org/'
        'spreadsheetml/2006/main">'
        '<sheetData>%s</sheetData>'
        '</worksheet>' % "".join(rows_xml))


def _format_search_terms(search_terms):
    """Comma-split, trim, drop empties, keep original case, join with ', '.

    Accepts None, a raw SEARCH_TERMS string, or an iterable of terms.
    """
    if not search_terms:
        return ""
    if isinstance(search_terms, str):
        parts = search_terms.split(",")
    else:
        parts = [p for item in search_terms for p in str(item).split(",")]
    return ", ".join(p.strip() for p in parts if p.strip())


def _xlsx_results_guide_xml(search_terms):
    """Build the 'Results Guide' worksheet (explicit row numbers; row 3 blank).

    Layout: r1 Search Configuration|Value; r2 Search Terms Used|<terms>;
    r4 Match Type|Score|Meaning; r5.. one row per MATCH_TYPE_SCORES entry.
    """
    layout = [
        (1, [("Search Configuration", False), ("Value", False)]),
        (2, [("Search Terms Used", False),
             (_format_search_terms(search_terms), False)]),
        (4, [("Match Type", False), ("Score", False), ("Meaning", False)]),
    ]
    r = 5
    for match_type, score in MATCH_TYPE_SCORES.items():
        layout.append((r, [(match_type, False), (score, True),
                           (MATCH_TYPE_MEANINGS.get(match_type, ""), False)]))
        r += 1
    rows_xml = "".join(
        '<row r="%d">%s</row>' % (
            row_no,
            "".join(_xlsx_cell(c, row_no, v, num)
                    for c, (v, num) in enumerate(cells)))
        for row_no, cells in layout)
    return _XLSX_DECL + (
        '<worksheet xmlns="http://schemas.openxmlformats.org/'
        'spreadsheetml/2006/main">'
        '<sheetData>%s</sheetData>'
        '</worksheet>' % rows_xml)


def _xlsx_workbook_xml(sheet_names):
    """Build xl/workbook.xml declaring the sheets in order (rId1, rId2...)."""
    sheets = "".join(
        '<sheet name="%s" sheetId="%d" r:id="rId%d"/>'
        % (_xlsx_escape(name), i + 1, i + 1)
        for i, name in enumerate(sheet_names))
    return _XLSX_DECL + (
        '<workbook xmlns="http://schemas.openxmlformats.org/'
        'spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships">'
        '<sheets>%s</sheets>'
        '</workbook>' % sheets)


def write_xlsx(results, output_file, search_terms=None):
    """Write results to a three-sheet .xlsx workbook (stdlib only).

    Sheet 1 Score is the static score of each row's Match Type (not a file
    total) and its rows are sorted by Score desc, then Project, File Path,
    Matched Term (case-insensitive). Sheet 3 'Results Guide' lists the search
    terms used (search_terms, optional) and the static score table.

    Sheet 1 'Xaml Results' carries every row whose match_type is NOT
    'object-repository' (columns: Project, Score, File Path, Match Reason,
    Match Type, Matched Term, Matched Context). Sheet 2 'object Repo Results'
    carries only object-repository rows (columns: Project, Matched Term,
    Object Chain, Node Name, Node Type). All sheets are ALWAYS created with
    their header row, even when a sheet has no data rows (path mode leaves
    Sheet 2 header-only). Score is written as a numeric cell; all other cells
    are inline strings. Returns the output path, or None (logging only) when
    there are no results to write (mirrors the old write_csv contract).
    """
    if not results:
        logger.info("No results to write")
        return None

    sheet1_rows = []
    sheet2_rows = []
    for r in results:
        project = r.get("project", "")
        file_path = r.get("file_path", "")
        match_reason = r.get("match_reason", "")
        for row in r.get("rows", []):
            if row.get("match_type") == "object-repository":
                chain = row.get("matched_context", "")
                node_name = row.get("node_name")
                if not node_name and chain:
                    # Fall back to the last chain element if not threaded.
                    node_name = chain.split("->")[-1]
                sheet2_rows.append([
                    project,
                    row.get("matched_term", ""),
                    chain,
                    node_name or "",
                    row.get("node_type", "") or "",
                ])
            else:
                sheet1_rows.append([
                    project,
                    static_score(row.get("match_type")),
                    file_path,
                    # Prefer the row's own reason so Match Reason always agrees
                    # with this row's Matched Term / Match Type; fall back to
                    # the record-level reason for rows without one.
                    row.get("match_reason") or match_reason,
                    row.get("match_type", ""),
                    row.get("matched_term", ""),
                    row.get("matched_context", ""),
                ])

    # Sheet 1 only: Score desc, then Project, File Path, Matched Term
    # (case-insensitive). Sheet 2 keeps its insertion (results) order.
    sheet1_rows.sort(key=lambda x: (-x[1], str(x[0]).lower(),
                                    str(x[2]).lower(), str(x[5]).lower()))

    sheet1_xml = _xlsx_sheet_xml(_SHEET1_HEADER, sheet1_rows,
                                 _SHEET1_SCORE_COL)
    sheet2_xml = _xlsx_sheet_xml(_SHEET2_HEADER, sheet2_rows,
                                 _SHEET2_SCORE_COL)
    sheet3_xml = _xlsx_results_guide_xml(search_terms)
    workbook_xml = _xlsx_workbook_xml(
        [_SHEET1_NAME, _SHEET2_NAME, _SHEET3_NAME])

    with zipfile.ZipFile(output_file, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _XLSX_CONTENT_TYPES)
        zf.writestr("_rels/.rels", _XLSX_RELS)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", _XLSX_WORKBOOK_RELS)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1_xml)
        zf.writestr("xl/worksheets/sheet2.xml", sheet2_xml)
        zf.writestr("xl/worksheets/sheet3.xml", sheet3_xml)

    logger.info("Saved: %s", output_file)

    return output_file


# -------------------------------
# LOGGING
# -------------------------------
def configure_logging(level=None):
    """Configure root logging; level comes from LOG_LEVEL env (default INFO)."""
    if level is None:
        level = os.environ.get("LOG_LEVEL", "INFO").strip() or "INFO"

    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


# -------------------------------
# MAIN
# -------------------------------
def main():
    """Entry point: configure logging, load config, search, write XLSX."""
    configure_logging()
    logger.info("GitLab Intelligent Search starting")

    try:
        config = load_config()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    try:
        results = run_search(config)
    except GitLabAPIError as exc:
        logger.error("GitLab API error: %s", exc)
        return 1

    logger.info("Total matches: %d", len(results))
    write_xlsx(results, config.output_file,
               search_terms=config.search_input_raw)

    # Content mode: write the JSON report alongside the .xlsx (design S9,
    # NIT-2).
    # Reuse the same already-sorted results list; path mode writes no JSON.
    report_objs = [r["report"] for r in results if r.get("report") is not None]
    write_json(report_objs, json_path_for(config.output_file))

    logger.info("Completed")

    return 0


if __name__ == "__main__":
    sys.exit(main())
