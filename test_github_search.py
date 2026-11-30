# -*- coding: utf-8 -*-
#
# Created By: Prabu Munuswamy
#
"""Unit tests for github_search.

Hermetic: no real network calls are made. The module's API helpers
(get_repo_tree / get_repositories) are replaced with stubs that return canned data
or raise GitHubAPIError.
"""

import threading
import unittest

import github_search
from github_search import Config, ConfigError, GitHubAPIError


def _config(**overrides):
    """Build a Config with sensible test defaults, overridable per test."""
    params = dict(
        api_url="https://api.example",
        token="x",
        owner="acme",
        search_input="reconciler",
        max_threads=2,
        output_file=None,
    )
    params.update(overrides)
    return Config(**params)


class SmartMatchScoreTests(unittest.TestCase):
    """Guard the segment-aware scoring behaviour (design S5)."""

    def test_exact_match_scores_ten(self):
        self.assertEqual(
            github_search.smart_match_score("reconciler", "reconciler"), 10)

    def test_substring_match_scores_five(self):
        # "reconciler" is a whole token after splitting on '_' and '.'.
        self.assertEqual(
            github_search.smart_match_score(
                "reconciler", "src/reconciler_util.py"),
            5,
        )

    def test_crm_in_hash_scores_zero(self):
        # AC-1: "crm" is only an interior substring of the opaque hash token,
        # and the path lives under excluded dot-folders -> 0.
        self.assertEqual(
            github_search.smart_match_score(
                "crm", "acme/proj/.objects/0NClc_z0fd0yUt3ZCrmHDqQ"),
            0,
        )

    def test_crm_in_hash_scores_zero_even_without_exclusion(self):
        # Even outside an excluded folder, the hash tokenizes to opaque tokens
        # so "crm" is not a whole token / prefix / suffix -> 0.
        self.assertEqual(
            github_search.smart_match_score(
                "crm", "acme/proj/data/0NClc_z0fd0yUt3ZCrmHDqQ"),
            0,
        )

    def test_crm_whole_token_scores_five(self):
        score, parts = github_search.smart_match(
            "crm", "acme/proj/01 Navigate To Open CRMDesk.xaml")
        self.assertEqual(score, 5)
        reason = github_search.render_match_reason(parts)
        self.assertIn("matched token 'CRM'", reason)

    def test_crm_whole_segment_scores_ten(self):
        self.assertEqual(
            github_search.smart_match_score("crm", "acme/proj/CRM"), 10)

    def test_prefix_of_token_scores_two(self):
        self.assertEqual(
            github_search.smart_match_score("nav", "acme/proj/Navigate"), 2)


class MultiWordMatchTests(unittest.TestCase):

    def test_consecutive_tokens_positive(self):
        self.assertEqual(
            github_search.smart_match_score(
                "business partner", "acme/proj/Business_Partner_Search"),
            5,
        )

    def test_whole_segment_positive(self):
        self.assertEqual(
            github_search.smart_match_score(
                "business partner", "acme/proj/Business Partner"),
            10,
        )

    def test_order_mismatch_negative(self):
        self.assertEqual(
            github_search.smart_match_score(
                "business partner", "acme/proj/PartnerBusinessList"),
            0,
        )


class TokenizeSegmentTests(unittest.TestCase):

    def test_tokenizer_table(self):
        cases = [
            ("0NClc_z0fd0yUt3ZCrmHDqQ", ["0NClc", "z0fd0yUt3ZCrmHDqQ"]),
            ("CRM", ["CRM"]),
            ("CRMDesk", ["CRM", "Desk"]),
            ("XMLParser", ["XML", "Parser"]),
            ("TA_Navigation", ["TA", "Navigation"]),
            ("smartclient2010", ["smartclient2010"]),
            ("Business_Partner_Search", ["Business", "Partner", "Search"]),
        ]
        for segment, expected in cases:
            self.assertEqual(
                github_search.tokenize_segment(segment), expected,
                "tokenize_segment(%r)" % segment)

    def test_segment_path_drops_empty(self):
        self.assertEqual(
            github_search.segment_path("/a//b/c/"), ["a", "b", "c"])


class ExclusionTests(unittest.TestCase):

    def test_default_dot_folder_excluded(self):
        self.assertEqual(
            github_search.smart_match_score(
                "objects", "acme/proj/.objects/reconciler"),
            0,
        )

    def test_empty_exclude_paths_disables_exclusion(self):
        # With exclusion disabled, the same segment can score again.
        score, _ = github_search._smart_match(
            "reconciler", "acme/proj/.objects/reconciler",
            exclude_names=set(), exclude_dotfolders=False)
        self.assertEqual(score, 10)


class LoadConfigTests(unittest.TestCase):

    def _env(self, **extra):
        env = {
            "GITHUB_TOKEN": "tok",
            "GITHUB_OWNER": "acme",
            "SEARCH_TERMS": "reconciler",
        }
        env.update(extra)
        return env

    def test_search_mode_is_always_content(self):
        # The tool is fixed to content mode; SEARCH_MODE is ignored entirely.
        cfg = github_search.load_config(env=self._env(), is_tty=False)
        self.assertEqual(cfg.search_mode, "content")

    def test_search_mode_env_var_is_ignored(self):
        # Even a bogus SEARCH_MODE is ignored rather than raising.
        cfg = github_search.load_config(
            env=self._env(SEARCH_MODE="bogus"), is_tty=False)
        self.assertEqual(cfg.search_mode, "content")

    def test_exclude_paths_unset_uses_defaults(self):
        cfg = github_search.load_config(env=self._env(), is_tty=False)
        self.assertEqual(cfg.search_mode, "content")
        self.assertTrue(cfg.exclude_dotfolders)
        self.assertIn("objects", cfg.exclude_names)

    def test_exclude_paths_empty_disables(self):
        cfg = github_search.load_config(
            env=self._env(EXCLUDE_PATHS=""), is_tty=False)
        self.assertEqual(cfg.exclude_names, set())
        self.assertFalse(cfg.exclude_dotfolders)

    def test_exclude_paths_list_replaces(self):
        cfg = github_search.load_config(
            env=self._env(EXCLUDE_PATHS=".objects, node_modules"),
            is_tty=False)
        self.assertEqual(cfg.exclude_names, {"objects", "node_modules"})
        self.assertTrue(cfg.exclude_dotfolders)

    def test_output_file_extension_normalized_to_xlsx(self):
        # A .csv OUTPUT_FILE becomes .xlsx; an extension-less name gains .xlsx;
        # an explicit .xlsx is preserved; and the unset default ends .xlsx.
        cfg = github_search.load_config(
            env=self._env(OUTPUT_FILE="results.csv"), is_tty=False)
        self.assertTrue(cfg.output_file.endswith(".xlsx"))
        self.assertEqual(cfg.output_file, "results.xlsx")

        cfg = github_search.load_config(
            env=self._env(OUTPUT_FILE="out"), is_tty=False)
        self.assertEqual(cfg.output_file, "out.xlsx")

        cfg = github_search.load_config(
            env=self._env(OUTPUT_FILE="report.xlsx"), is_tty=False)
        self.assertEqual(cfg.output_file, "report.xlsx")

        cfg = github_search.load_config(env=self._env(), is_tty=False)
        self.assertTrue(cfg.output_file.endswith(".xlsx"))

    def test_max_file_threads_default(self):
        # Unset MAX_FILE_THREADS -> DEFAULT_MAX_FILE_THREADS (4).
        cfg = github_search.load_config(env=self._env(), is_tty=False)
        self.assertEqual(cfg.max_file_threads,
                         github_search.DEFAULT_MAX_FILE_THREADS)
        self.assertEqual(cfg.max_file_threads, 4)

    def test_max_file_threads_valid(self):
        cfg = github_search.load_config(
            env=self._env(MAX_FILE_THREADS="8"), is_tty=False)
        self.assertEqual(cfg.max_file_threads, 8)

    def test_max_file_threads_non_positive_falls_back(self):
        for bad in ("0", "-3"):
            cfg = github_search.load_config(
                env=self._env(MAX_FILE_THREADS=bad), is_tty=False)
            self.assertEqual(cfg.max_file_threads, 4)

    def test_max_file_threads_non_integer_falls_back(self):
        cfg = github_search.load_config(
            env=self._env(MAX_FILE_THREADS="abc"), is_tty=False)
        self.assertEqual(cfg.max_file_threads, 4)

    def test_max_threads_and_file_threads_independent(self):
        # Setting one knob does not change the other.
        cfg = github_search.load_config(
            env=self._env(MAX_THREADS="9"), is_tty=False)
        self.assertEqual(cfg.max_threads, 9)
        self.assertEqual(cfg.max_file_threads, 4)

        cfg = github_search.load_config(
            env=self._env(MAX_FILE_THREADS="7"), is_tty=False)
        self.assertEqual(cfg.max_threads, github_search.DEFAULT_MAX_THREADS)
        self.assertEqual(cfg.max_file_threads, 7)


class ConfigDefaultsTests(unittest.TestCase):

    def test_config_defaults_max_file_threads(self):
        # A Config built the way the _config helper builds it (no
        # max_file_threads) still works and defaults to 4.
        cfg = Config(
            api_url="https://api.example",
            token="x",
            owner="acme",
            search_input="reconciler",
            max_threads=2,
            output_file=None,
        )
        self.assertEqual(cfg.max_file_threads,
                         github_search.DEFAULT_MAX_FILE_THREADS)
        self.assertEqual(cfg.max_file_threads, 4)

    def test_config_positional_signature_intact(self):
        # The positional signature used by callers is unchanged: six
        # positional args still build a valid Config with the default.
        cfg = Config("u", "t", "g", "s", 2, None)
        self.assertEqual(cfg.max_threads, 2)
        self.assertEqual(cfg.max_file_threads, 4)


class ExecutorWiringTests(unittest.TestCase):
    """Capture the max_workers passed to each ThreadPoolExecutor site while
    driving process_repository in content mode with stubbed tree + fetch, to
    prove level-1 uses max_threads and levels 2/3 use max_file_threads."""

    def setUp(self):
        self._orig_executor = github_search.ThreadPoolExecutor
        self._orig_get_repo_tree = github_search.get_repo_tree
        self._orig_fetch = github_search.fetch_file_text
        self.results = []
        self.lock = threading.Lock()

    def tearDown(self):
        github_search.ThreadPoolExecutor = self._orig_executor
        github_search.get_repo_tree = self._orig_get_repo_tree
        github_search.fetch_file_text = self._orig_fetch

    def test_per_repository_executors_use_max_file_threads(self):
        captured = []
        orig = self._orig_executor

        def capturing_executor(*args, **kwargs):
            captured.append(kwargs.get("max_workers"))
            return orig(*args, **kwargs)

        github_search.ThreadPoolExecutor = capturing_executor

        def fake_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            return [
                {"type": "blob", "path": "Main.xaml"},
                {"type": "blob",
                 "path": ".objects/AcmeHomeScreen/BusinessPartner.metadata"},
            ]

        github_search.get_repo_tree = fake_tree

        def fake_fetch(base_url, repo, path, headers):
            # Return minimal content so both per-repo passes execute.
            return "<Activity>btn_Cancel</Activity>"

        github_search.fetch_file_text = fake_fetch

        cfg = _config(search_input="cancel", search_mode="content",
                      max_threads=2, max_file_threads=3)
        repo = {"name": "Repo", "id": 1,
                   "full_name": "acme/Repo",
                   "default_branch": "main"}

        github_search.process_repository(
            repo, 0, 1, cfg, {"Authorization": "Bearer x"},
            self.results, self.lock,
        )

        # process_repository is invoked directly (not via the level-1 executor),
        # so every ThreadPoolExecutor created here is a per-repo site and
        # must use max_file_threads (3), not max_threads (2).
        self.assertTrue(captured, "expected per-repo executors to run")
        for workers in captured:
            self.assertEqual(workers, 3)

    def test_level1_executor_uses_max_threads(self):
        captured = []
        orig = self._orig_executor

        def capturing_executor(*args, **kwargs):
            captured.append(kwargs.get("max_workers"))
            return orig(*args, **kwargs)

        github_search.ThreadPoolExecutor = capturing_executor

        def no_projects(owner, api_url, headers, **kwargs):
            return []

        orig_get_repositories = github_search.get_repositories
        github_search.get_repositories = no_projects
        self.addCleanup(
            lambda: setattr(github_search, "get_repositories", orig_get_repositories))

        cfg = _config(max_threads=6, max_file_threads=3)
        github_search.run_search(cfg)

        # With no repos, only the level-1 executor is created, and it must
        # use max_threads (6).
        self.assertEqual(captured, [6])


class ProcessRepositoryTests(unittest.TestCase):

    def setUp(self):
        self._orig_get_repo_tree = github_search.get_repo_tree
        self.results = []
        self.lock = threading.Lock()

    def tearDown(self):
        github_search.get_repo_tree = self._orig_get_repo_tree

    def test_tree_fetch_error_is_skipped(self):
        def boom(api_url, repo, headers):
            url = repo.get("full_name", "")
            raise GitHubAPIError("Resource not found (HTTP 404) for %s" % url)

        github_search.get_repo_tree = boom

        repo = {"name": "EmptyRepo", "id": 231256,
                   "full_name": "acme/EmptyRepo"}

        # Must not raise and must not append any results for the repo.
        github_search.process_repository(
            repo, 0, 1, _config(), {"Authorization": "Bearer x"},
            self.results, self.lock,
        )

        self.assertEqual(self.results, [])

    def test_matching_blob_is_recorded(self):
        def fake_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            return [
                # Exact path match -> +10.
                {"type": "blob", "path": "reconciler"},
                {"type": "tree", "path": "docs"},
            ]

        github_search.get_repo_tree = fake_tree

        repo = {"name": "GoodRepo", "id": 100,
                   "full_name": "acme/GoodRepo"}

        github_search.process_repository(
            repo, 0, 1, _config(), {"Authorization": "Bearer x"},
            self.results, self.lock,
        )

        self.assertEqual(len(self.results), 1)
        entry = self.results[0]
        self.assertEqual(entry["repository"], "GoodRepo")
        self.assertEqual(entry["score"], 2)  # static path score
        self.assertEqual(entry["file_path"], "acme/GoodRepo/reconciler")
        self.assertEqual(len(entry["rows"]), 1)
        self.assertEqual(entry["rows"][0]["match_type"], "path")
        self.assertEqual(entry["rows"][0]["matched_term"], "reconciler")
        self.assertEqual(entry["rows"][0]["matched_context"], "reconciler")
        self.assertEqual(entry["rows"][0]["match_reason"],
                         entry["match_reason"])
        self.assertIsNone(entry["report"])

    def test_uipath_sidecars_are_dropped(self):
        # The .xaml matches on its CRMDesk folder; the auto-generated
        # .xaml.json / .xaml.svg sidecars must NOT produce duplicate rows,
        # but a genuine data .json is unaffected.
        def fake_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            return [
                {"type": "blob", "path": "CRMDesk/TA_SelectTabCRMDesk.xaml"},
                {"type": "blob", "path": "CRMDesk/TA_SelectTabCRMDesk.xaml.json"},
                {"type": "blob", "path": "CRMDesk/TA_SelectTabCRMDesk.xaml.svg"},
                {"type": "blob", "path": "CRMDesk/CRM_Sheet.json"},
            ]

        github_search.get_repo_tree = fake_tree

        repo = {"name": "Lib", "id": 101,
                   "full_name": "acme/Lib"}

        github_search.process_repository(
            repo, 0, 1, _config(search_input="crm"),
            {"Authorization": "Bearer x"}, self.results, self.lock,
        )

        paths = sorted(e["file_path"] for e in self.results)
        self.assertEqual(paths, [
            "acme/Lib/CRMDesk/CRM_Sheet.json",
            "acme/Lib/CRMDesk/TA_SelectTabCRMDesk.xaml",
        ])


class RunSearchTests(unittest.TestCase):

    def setUp(self):
        self._orig_get_repositories = github_search.get_repositories
        self._orig_get_repo_tree = github_search.get_repo_tree

    def tearDown(self):
        github_search.get_repositories = self._orig_get_repositories
        github_search.get_repo_tree = self._orig_get_repo_tree

    def test_one_bad_repository_does_not_lose_results(self):
        repos = [
            {"name": "EmptyRepo", "id": 231256,
             "full_name": "acme/EmptyRepo"},
            {"name": "GoodRepo", "id": 100,
             "full_name": "acme/GoodRepo"},
        ]

        def fake_get_repositories(owner, api_url, headers, **kwargs):
            return repos

        def fake_get_repo_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            if repo["id"] == 231256:
                raise GitHubAPIError(
                    "Resource not found (HTTP 404) for %s" % url)
            if repo["id"] == 100:
                return [{"type": "blob", "path": "reconciler"}]
            raise AssertionError("unexpected url: %s" % url)

        github_search.get_repositories = fake_get_repositories
        github_search.get_repo_tree = fake_get_repo_tree

        config = _config(owner="acme")

        results = github_search.run_search(config)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["repository"], "GoodRepo")
        self.assertEqual(results[0]["score"], 2)  # static path score


# ---------------------------------------------------------------------------
# Tier 2 (content mode) tests - all hermetic: _do_get / get_raw_file /
# fetch_file_text are stubbed so NO network happens.
# ---------------------------------------------------------------------------
import json
import os
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from github_search import _NOT_FOUND

# SpreadsheetML main namespace, stripped when reading sheet/workbook XML.
_SSML_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _xlsx_localname(tag):
    """Strip any {namespace} prefix from an ElementTree tag."""
    return tag.split("}", 1)[1] if tag and tag[0] == "{" else tag


def _xlsx_sheet_names(path):
    """Return the ordered sheet names declared in xl/workbook.xml."""
    with zipfile.ZipFile(path) as zf:
        root = ET.fromstring(zf.read("xl/workbook.xml"))
    names = []
    for elem in root.iter():
        if _xlsx_localname(elem.tag) == "sheet":
            names.append(elem.attrib.get("name"))
    return names


def _xlsx_sheet_rows(path, sheet_number):
    """Parse xl/worksheets/sheetN.xml into (header, data_rows).

    Each returned row is a list of cell text values (inline-string text, or
    the numeric <v> text for number cells), in column order.
    """
    with zipfile.ZipFile(path) as zf:
        root = ET.fromstring(
            zf.read("xl/worksheets/sheet%d.xml" % sheet_number))

    all_rows = []
    for row_elem in root.iter():
        if _xlsx_localname(row_elem.tag) != "row":
            continue
        cells = []
        for cell in row_elem:
            if _xlsx_localname(cell.tag) != "c":
                continue
            text = ""
            for child in cell.iter():
                local = _xlsx_localname(child.tag)
                if local == "t" and child.text is not None:
                    text = child.text
                elif local == "v" and child.text is not None:
                    text = child.text
            cells.append(text)
        all_rows.append(cells)

    header = all_rows[0] if all_rows else []
    data_rows = all_rows[1:]
    return header, data_rows


class GetRawFileTests(unittest.TestCase):
    """get_raw_file 200/404 via a stubbed _do_get (design S8.3)."""

    def setUp(self):
        self._orig_do_get = github_search._do_get

    def tearDown(self):
        github_search._do_get = self._orig_do_get

    def test_200_returns_decoded_text(self):
        github_search._do_get = lambda url, headers: (200, b"hello world", {})
        text = github_search.get_raw_file(
            "https://api.example", "acme/bots", "a/b.xaml", "main", {})
        self.assertEqual(text, "hello world")

    def test_200_empty_body_is_not_not_found(self):
        github_search._do_get = lambda url, headers: (200, b"", {})
        text = github_search.get_raw_file(
            "https://api.example", "acme/bots", "a/b.xaml", "main", {})
        self.assertEqual(text, "")
        self.assertIsNot(text, _NOT_FOUND)

    def test_404_returns_sentinel(self):
        github_search._do_get = lambda url, headers: (404, b"", {})
        result = github_search.get_raw_file(
            "https://api.example", "acme/bots", "a/b.xaml", "main", {})
        self.assertIs(result, _NOT_FOUND)

    def test_path_is_url_encoded(self):
        captured = {}

        def fake(url, headers):
            captured["url"] = url
            captured["accept"] = headers.get("Accept")
            return (200, b"ok", {})

        github_search._do_get = fake
        github_search.get_raw_file(
            "https://api.example", "acme/bots",
            "Business Partner/01_Search.xaml", "main",
            {"Accept": "application/vnd.github+json"})
        self.assertEqual(
            captured["url"],
            "https://api.example/repos/acme/bots/contents/"
            "Business%20Partner/01_Search.xaml?ref=main")
        # The raw media type returns file bytes instead of base64 JSON.
        self.assertEqual(captured["accept"],
                         "application/vnd.github.raw+json")


class FetchFileTextTests(unittest.TestCase):
    """fetch_file_text de-duplicated ref fallback order (design S8.4)."""

    def setUp(self):
        self._orig = github_search.get_raw_file

    def tearDown(self):
        github_search.get_raw_file = self._orig

    def test_dedup_ref_order(self):
        # default_branch == "main" -> refs should be ["main", "master"].
        tried = []

        def fake(api_url, pid, file_path, ref, headers):
            tried.append(ref)
            return _NOT_FOUND

        github_search.get_raw_file = fake
        result = github_search.fetch_file_text(
            "https://api.example", {"id": 1, "full_name": "acme/bots", "default_branch": "main"},
            "a.xaml", {})
        self.assertIsNone(result)
        self.assertEqual(tried, ["main", "master"])

    def test_first_hit_short_circuits(self):
        tried = []

        def fake(api_url, pid, file_path, ref, headers):
            tried.append(ref)
            if ref == "develop":
                return "<x/>"
            return _NOT_FOUND

        github_search.get_raw_file = fake
        result = github_search.fetch_file_text(
            "https://api.example", {"id": 1, "full_name": "acme/bots", "default_branch": "develop"},
            "a.xaml", {})
        self.assertEqual(result, "<x/>")
        self.assertEqual(tried, ["develop"])

    def test_all_404_returns_none(self):
        github_search.get_raw_file = (
            lambda gu, pid, fp, ref, h: _NOT_FOUND)
        result = github_search.fetch_file_text(
            "https://api.example", {"id": 1, "full_name": "acme/bots", "default_branch": "x"},
            "a.xaml", {})
        self.assertIsNone(result)


_GOOD_XAML = """<?xml version="1.0" encoding="utf-8"?>
<Activity xmlns="http://schemas.microsoft.com/netfx/2009/xaml/activities"
          xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
          xmlns:ui="http://schemas.uipath.com/workflow/activities"
          xmlns:uix="http://schemas.uipath.com/workflow/activities/uix"
          xmlns:tg="clr-namespace:MyLib">
  <ui:InvokeWorkflowFile DisplayName="Open CRM Desk"
                         WorkflowFileName="ReusableUtils/OpenCRMDesk.xaml" />
  <uix:TargetApp Selector="&lt;wnd app='smartclient.exe' /&gt;"
                 FilePath="*smartclient.exe" />
  <x:Property Name="in_AccountId" Type="InArgument(x:String)" />
  <tg:TA_Navigation DisplayName="Navigate" />
</Activity>
"""


class ExtractXamlRefsTests(unittest.TestCase):
    """extract_xaml_refs on well-formed and malformed XAML (design S8.6)."""

    def test_well_formed_extraction(self):
        refs = github_search.extract_xaml_refs(_GOOD_XAML)
        # Every array key always present.
        for key in ("invoked_workflows", "selectors", "display_names",
                    "arguments", "activities", "text_snippets"):
            self.assertIn(key, refs)
        self.assertEqual(
            refs["invoked_workflows"], ["ReusableUtils/OpenCRMDesk.xaml"])
        self.assertEqual(len(refs["selectors"]), 1)
        self.assertEqual(
            refs["selectors"][0]["file_path"], "*smartclient.exe")
        self.assertIn("smartclient.exe", refs["selectors"][0]["selector"])
        self.assertIn("Open CRM Desk", refs["display_names"])
        self.assertIn("Navigate", refs["display_names"])
        self.assertIn("in_AccountId", refs["arguments"])
        self.assertIn("TA_Navigation", refs["activities"])

    def test_bom_prefixed_xaml_parses_as_xml(self):
        # UiPath writes .xaml as UTF-8-with-BOM; a leading U+FEFF must be
        # stripped so ElementTree parses it as XML instead of dropping to the
        # regex fallback. The XML path yields the same structured refs as the
        # BOM-free input.
        refs = github_search.extract_xaml_refs("\ufeff" + _GOOD_XAML)
        self.assertEqual(
            refs["invoked_workflows"], ["ReusableUtils/OpenCRMDesk.xaml"])
        self.assertEqual(len(refs["selectors"]), 1)
        self.assertEqual(
            refs["selectors"][0]["file_path"], "*smartclient.exe")
        self.assertIn("TA_Navigation", refs["activities"])

    def test_malformed_falls_back_to_regex(self):
        truncated = (
            '<Activity><ui:InvokeWorkflowFile '
            'WorkflowFileName="Foo/Bar.xaml" '
            'DisplayName="Do Thing"><uix:TargetApp '
            'Selector="sel-text" FilePath=\'*app.exe\' '
            '<tg:TA_HandleExceptions'
        )
        refs = github_search.extract_xaml_refs(truncated)
        # Returns the dict shape, does not raise.
        for key in ("invoked_workflows", "selectors", "display_names",
                    "arguments", "activities", "text_snippets"):
            self.assertIn(key, refs)
        self.assertIn("Foo/Bar.xaml", refs["invoked_workflows"])
        self.assertIn("Do Thing", refs["display_names"])
        self.assertIn("TA_HandleExceptions", refs["activities"])
        selectors = refs["selectors"]
        self.assertTrue(any(s["selector"] == "sel-text" for s in selectors))
        self.assertTrue(any(s["file_path"] == "*app.exe" for s in selectors))


class ContentScoringTests(unittest.TestCase):
    """Content-bonus capping (design S8.7)."""

    def test_bonus_capped_at_five(self):
        # Term "crm" matches path (whole token), a selector, and a display
        # name; its content bonus must cap at +5, so total = path(5) + 5 = 10.
        refs = {
            "invoked_workflows": [],
            "selectors": [{"selector": "CRM thing", "file_path": ""}],
            "display_names": ["CRM"],
            "arguments": [],
            "activities": [],
            "text_snippets": [],
        }
        total, rows, matched = github_search.score_content(
            ["crm"], refs, path_score=5)
        self.assertEqual(total, 10)
        self.assertIn("crm", matched)
        # Distinct (match_type, term, context) rows were still emitted.
        self.assertGreaterEqual(len(rows), 2)

    def test_no_content_match(self):
        refs = {k: [] for k in (
            "invoked_workflows", "selectors", "display_names",
            "arguments", "activities", "text_snippets")}
        total, rows, matched = github_search.score_content(
            ["crm"], refs, path_score=0)
        self.assertEqual(total, 0)
        self.assertEqual(rows, [])
        self.assertEqual(matched, [])


class ContentModeProcessRepositoryTests(unittest.TestCase):
    """Content-mode process_repository + write_json (design S8.2-9), fetch stubbed."""

    def setUp(self):
        self._orig_get_repo_tree = github_search.get_repo_tree
        self._orig_fetch = github_search.fetch_file_text
        self.results = []
        self.lock = threading.Lock()

    def tearDown(self):
        github_search.get_repo_tree = self._orig_get_repo_tree
        github_search.fetch_file_text = self._orig_fetch

    def test_content_rows_and_report(self):
        def fake_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            return [
                {"type": "blob", "path": "Flows/Main.xaml"},
                {"type": "blob", "path": ".objects/hidden.xaml"},
                {"type": "blob", "path": "README.md"},
            ]

        def fake_fetch(api_url, repo, file_path, headers):
            self.assertNotIn(".objects", file_path)  # excluded, never fetched
            if file_path == "Flows/Main.xaml":
                return _GOOD_XAML
            return None

        github_search.get_repo_tree = fake_tree
        github_search.fetch_file_text = fake_fetch

        config = _config(search_input="crm", search_mode="content")
        repo = {"name": "Repo", "id": 5,
                   "full_name": "acme/Repo",
                   "default_branch": "main"}

        github_search.process_repository(
            repo, 0, 1, config, {"Authorization": "Bearer x"},
            self.results, self.lock)

        self.assertEqual(len(self.results), 1)
        entry = self.results[0]
        self.assertEqual(entry["file_path"], "acme/Repo/Flows/Main.xaml")
        self.assertIsNotNone(entry["report"])
        # crm matches the "Open CRM Desk" display name; Main.xaml basename has
        # no crm token -> Activity Reference row.
        match_types = {r["match_type"] for r in entry["rows"]}
        self.assertIn("Activity Reference", match_types)
        self.assertNotIn("Activity", match_types)
        for r in entry["rows"]:
            if r["match_type"] == "Activity Reference":
                self.assertEqual(r["matched_term"], "crm")
                # Per-row Match Reason must describe THIS row's own hit (its
                # term + type), not the file-level path reason.
                self.assertEqual(
                    r["match_reason"],
                    "term 'crm' matched activity reference '%s'"
                    % r["matched_context"])

        report = entry["report"]
        self.assertEqual(report["default_branch"], "main")
        self.assertIn("crm", report["matched_terms"])
        for key in ("invoked_workflows", "selectors", "display_names",
                    "arguments", "activities", "text_snippets"):
            self.assertIn(key, report)

        # write_json emits the S9.2 JSON array to a temp path.
        fd, path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        json_path = github_search.json_path_for(path)
        try:
            report_objs = [r["report"] for r in self.results]
            written = github_search.write_json(report_objs, json_path)
            self.assertEqual(written, json_path)
            with open(json_path, encoding="utf-8") as f:
                data = json.load(f)
            self.assertIsInstance(data, list)
            self.assertEqual(data[0]["repository"], "Repo")
            self.assertIn("selectors", data[0])
        finally:
            for p in (path, json_path):
                if os.path.exists(p):
                    os.remove(p)

    def test_project_json_does_not_trigger_xml_parse(self):
        # project.json is JSON, not XAML. It must NOT be run through the XML
        # parser (which would always fail at column 0 and log a spurious
        # "Falling back to text scan for XAML" warning). Assert no such warning
        # is logged while a project.json candidate is processed.
        def fake_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            return [{"type": "blob", "path": "project.json"}]

        def fake_fetch(api_url, repo, file_path, headers):
            return '{\r\n  "name": "SomeProject",\r\n  "main": "Main.xaml"\r\n}'

        github_search.get_repo_tree = fake_tree
        github_search.fetch_file_text = fake_fetch

        config = _config(search_input="someproject", search_mode="content")
        repo = {"name": "Repo", "id": 7,
                   "full_name": "acme/Repo",
                   "default_branch": "main"}

        with self.assertLogs("github_search", level="WARNING") as cm:
            github_search.process_repository(
                repo, 0, 1, config, {"Authorization": "Bearer x"},
                self.results, self.lock)
            # Emit one warning so assertLogs has something and we can assert
            # the XAML-fallback warning specifically is absent.
            github_search.logger.warning("sentinel")
        self.assertFalse(
            any("Falling back to text scan for XAML" in m for m in cm.output),
            "project.json must not trigger the XAML parser fallback")

    def test_path_mode_writes_no_json(self):
        # write_json on an empty report list is a no-op returning None.
        self.assertIsNone(github_search.write_json([], "ignored.json"))


class GetRequest404Tests(unittest.TestCase):
    """Regression: get_request still raises on 404 (design S8.3 / S11)."""

    def setUp(self):
        self._orig_do_get = github_search._do_get

    def tearDown(self):
        github_search._do_get = self._orig_do_get

    def test_404_still_raises(self):
        github_search._do_get = lambda url, headers: (404, b"", {})
        with self.assertRaises(GitHubAPIError):
            github_search.get_request("https://api.example/users/acme", {})

    def test_200_parses_json(self):
        github_search._do_get = lambda url, headers: (200, b'[{"a":1}]', {})
        self.assertEqual(
            github_search.get_request("https://api.example/x", {}), [{"a": 1}])


# ---------------------------------------------------------------------------
# Object-repository matching (content mode only) - all hermetic. The raw-file
# fetch (fetch_file_text) and tree listing (get_repo_tree) are stubbed so NO
# network happens. Fixtures reproduce the UiPath .objects tree shape:
# Library -> App(AcmeHomeScreen) -> AppVersion(1.0.0) -> Screen(BusinessPartner)
# -> Element(btn_Cancel|btn_OK|BusinessPartnerName), wired by Reference/ParentRef.
# ---------------------------------------------------------------------------
_LIB = "7B9LbSRKoUetyDcwQNt90w"


def _meta(name, type_, node_id, parent_id=None):
    """Build a realistic .metadata JSON string for the fixture tree."""
    obj = {"Id": node_id, "Type": type_,
           "Reference": "%s/%s" % (_LIB, node_id)}
    if name is not None:
        obj["Name"] = name
    if parent_id is not None:
        obj["ParentRef"] = "%s/%s" % (_LIB, parent_id)
    return json.dumps(obj)


# Fixture metadata text keyed by the (fake) blob path within the repo tree.
_OBJ_TREE = {
    ".objects/.metadata":
        json.dumps({"Id": _LIB, "Type": "Library"}),  # no Name/Reference
    ".objects/aphs/.metadata":
        _meta("AcmeHomeScreen", "App", "aphs"),
    ".objects/aphs/ver1/.metadata":
        _meta("1.0.0", "AppVersion", "ver1", "aphs"),
    ".objects/aphs/ver1/bpsc/.metadata":
        _meta("BusinessPartner", "Screen", "bpsc", "ver1"),
    ".objects/aphs/ver1/bpsc/cnl_/.metadata":
        _meta("btn_Cancel", "Element", "cnl_", "bpsc"),
    ".objects/aphs/ver1/bpsc/ok__/.metadata":
        _meta("btn_OK", "Element", "ok__", "bpsc"),
    ".objects/aphs/ver1/bpsc/bpn_/.metadata":
        _meta("BusinessPartnerName", "Element", "bpn_", "bpsc"),
}


class ObjectRepoHelperTests(unittest.TestCase):
    """Pure helpers for object-repository matching (no network)."""

    def test_is_object_repo_metadata(self):
        self.assertTrue(github_search._is_object_repo_metadata(
            "a/.objects/EGg_/.metadata"))
        self.assertTrue(github_search._is_object_repo_metadata(
            ".objects/.metadata"))
        # .type repeats Type and is NOT re-admitted.
        self.assertFalse(github_search._is_object_repo_metadata(
            "a/.objects/EGg_/.type"))
        # .data leaf blobs are NOT re-admitted.
        self.assertFalse(github_search._is_object_repo_metadata(
            "a/.objects/EGg_/.data/ObjectRepositoryScreenData/.content"))
        # ordinary .xaml is not a metadata blob.
        self.assertFalse(github_search._is_object_repo_metadata(
            "a/Flows/Main.xaml"))
        # a .metadata OUTSIDE .objects is not re-admitted.
        self.assertFalse(github_search._is_object_repo_metadata(
            "a/other/.metadata"))

    def test_parse_metadata_valid_and_invalid(self):
        node = github_search.parse_object_repo_metadata(
            _meta("btn_Cancel", "Element", "cnl_", "bpsc"))
        self.assertEqual(node["name"], "btn_Cancel")
        self.assertEqual(node["type"], "Element")
        self.assertEqual(node["reference"], "%s/cnl_" % _LIB)
        self.assertEqual(node["parentRef"], "%s/bpsc" % _LIB)
        # UiPath writes .metadata with a UTF-8 BOM; it must still parse.
        bom_node = github_search.parse_object_repo_metadata(
            "\ufeff" + _meta("btn_OK", "Element", "ok__", "bpsc"))
        self.assertEqual(bom_node["name"], "btn_OK")
        # Invalid JSON -> None (never raises).
        self.assertIsNone(
            github_search.parse_object_repo_metadata("{not json"))
        # Non-object JSON -> None.
        self.assertIsNone(
            github_search.parse_object_repo_metadata("[1, 2, 3]"))

    def test_build_tree_and_chain_collapses_appversion(self):
        nodes = [
            github_search.parse_object_repo_metadata(text)
            for text in _OBJ_TREE.values()
        ]
        by_ref = github_search.build_object_repo_tree(nodes)
        # Library root has no Reference -> not indexed.
        self.assertNotIn("%s/%s" % (_LIB, _LIB), by_ref)
        chain = github_search.object_repo_chain("%s/cnl_" % _LIB, by_ref)
        self.assertEqual(
            chain, ["AcmeHomeScreen", "BusinessPartner", "btn_Cancel"])
        # AppVersion '1.0.0' never appears in the chain.
        self.assertNotIn("1.0.0", chain)

    def test_chain_handles_cycle_safely(self):
        by_ref = {
            "a": {"name": "A", "type": "Element", "parentRef": "b"},
            "b": {"name": "B", "type": "Element", "parentRef": "a"},
        }
        chain = github_search.object_repo_chain("a", by_ref)
        # Terminates (no infinite loop) and includes both names once.
        self.assertEqual(sorted(chain), ["A", "B"])

    def test_object_repo_terms_preserve_camelcase(self):
        # "BusinessPartner" keeps its word boundary for multi-word detection
        # while the reported term is lower-cased.
        terms = github_search._object_repo_terms("Cancel, BusinessPartner")
        self.assertEqual(terms,
                         [("cancel", ["Cancel"]),
                          ("businesspartner", ["Business", "Partner"])])

    def test_match_node_friendly_name_only(self):
        self.assertEqual(
            github_search.match_object_repo_node(
                [("cancel", ["Cancel"])], "btn_Cancel"),
            [("cancel", 5)])
        # Screen node matches the whole segment (+10).
        self.assertEqual(
            github_search.match_object_repo_node(
                [("businesspartner", ["Business", "Partner"])],
                "BusinessPartner"),
            [("businesspartner", 10)])
        # The camelCase term also matches BusinessPartnerName as a run (+5).
        self.assertEqual(
            github_search.match_object_repo_node(
                [("businesspartner", ["Business", "Partner"])],
                "BusinessPartnerName"),
            [("businesspartner", 5)])
        # Non-matching term -> nothing.
        self.assertEqual(
            github_search.match_object_repo_node(
                [("nomatch", ["nomatch"])], "btn_Cancel"),
            [])


class ObjectRepoProcessRepositoryTests(unittest.TestCase):
    """End-to-end content-mode object-repository behaviour, fetch stubbed."""

    def setUp(self):
        self._orig_get_repo_tree = github_search.get_repo_tree
        self._orig_fetch = github_search.fetch_file_text
        self.results = []
        self.lock = threading.Lock()

    def tearDown(self):
        github_search.get_repo_tree = self._orig_get_repo_tree
        github_search.fetch_file_text = self._orig_fetch

    def _install_tree(self, fetched):
        """Stub the tree + fetch; record which .objects paths were fetched."""
        def fake_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            blobs = [{"type": "blob", "path": p} for p in _OBJ_TREE]
            blobs.append({"type": "blob", "path": "Flows/Main.xaml"})
            # A .data leaf that must NOT be fetched.
            blobs.append({"type": "blob",
                          "path": ".objects/aphs/ver1/bpsc/.data/x/.content"})
            return blobs

        def fake_fetch(api_url, repo, file_path, headers):
            if ".objects" in file_path:
                fetched.append(file_path)
                # Only .metadata under .objects is ever requested.
                self.assertTrue(file_path.endswith("/.metadata"),
                                "unexpected .objects fetch: %s" % file_path)
            if file_path in _OBJ_TREE:
                return _OBJ_TREE[file_path]
            if file_path == "Flows/Main.xaml":
                return _GOOD_XAML
            return None

        github_search.get_repo_tree = fake_tree
        github_search.fetch_file_text = fake_fetch

    def _run(self, search_input):
        fetched = []
        self._install_tree(fetched)
        config = _config(search_input=search_input, search_mode="content")
        repo = {"name": "Repo", "id": 5,
                   "full_name": "acme/Repo",
                   "default_branch": "main"}
        github_search.process_repository(
            repo, 0, 1, config, {"Authorization": "Bearer x"},
            self.results, self.lock)
        return fetched

    def _obj_rows(self):
        rows = []
        for e in self.results:
            for r in e["rows"]:
                if r["match_type"] == "object-repository":
                    rows.append((r, e))
        return rows

    def test_cancel_yields_element_chain(self):
        self._run("cancel")
        obj_rows = self._obj_rows()
        self.assertEqual(len(obj_rows), 1)
        row, entry = obj_rows[0]
        self.assertEqual(row["matched_term"], "cancel")
        self.assertEqual(
            row["matched_context"],
            "AcmeHomeScreen->BusinessPartner->btn_Cancel")
        self.assertEqual(
            entry["report"]["object_repository"][0]["chain"],
            ["AcmeHomeScreen", "BusinessPartner", "btn_Cancel"])
        self.assertEqual(
            entry["report"]["object_repository"][0]["node_type"], "Element")

    def test_businesspartner_matches_screen_and_element(self):
        # The user types the camelCase term "BusinessPartner"; it tokenizes to
        # [Business, Partner] so it matches both the Screen node (whole
        # segment) and the Element BusinessPartnerName (consecutive run).
        self._run("BusinessPartner")
        contexts = sorted(r["matched_context"] for r, _ in self._obj_rows())
        self.assertIn(
            "AcmeHomeScreen->BusinessPartner", contexts)  # the Screen node
        self.assertIn(
            "AcmeHomeScreen->BusinessPartner->BusinessPartnerName",
            contexts)  # the Element

    def test_appversion_never_in_any_chain(self):
        self._run("cancel")
        for _, entry in self._obj_rows():
            for e in entry["report"]["object_repository"]:
                self.assertNotIn("1.0.0", e["chain"])
                self.assertNotIn("1.0.0", e["chain_display"])

    def test_non_matching_term_yields_nothing(self):
        self._run("zzznomatch")
        self.assertEqual(self._obj_rows(), [])

    def test_data_leaf_never_fetched(self):
        fetched = self._run("cancel")
        for p in fetched:
            self.assertTrue(p.endswith("/.metadata"))
        self.assertNotIn(".objects/aphs/ver1/bpsc/.data/x/.content", fetched)

    def test_malformed_metadata_is_skipped(self):
        fetched = []
        def fake_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            return [{"type": "blob", "path": p} for p in (
                ".objects/.metadata",
                ".objects/aphs/.metadata",
                ".objects/aphs/ver1/.metadata",
                ".objects/aphs/ver1/bpsc/.metadata",
                ".objects/aphs/ver1/bpsc/cnl_/.metadata",
                ".objects/aphs/ver1/bad_/.metadata",  # malformed
            )]

        def fake_fetch(api_url, repo, file_path, headers):
            if file_path == ".objects/aphs/ver1/bad_/.metadata":
                return "{this is not valid json"
            return _OBJ_TREE.get(file_path)

        github_search.get_repo_tree = fake_tree
        github_search.fetch_file_text = fake_fetch
        config = _config(search_input="cancel", search_mode="content")
        repo = {"name": "Repo", "id": 5,
                   "full_name": "acme/Repo",
                   "default_branch": "main"}
        # Must not raise; still matches btn_Cancel.
        github_search.process_repository(
            repo, 0, 1, config, {"Authorization": "Bearer x"},
            self.results, self.lock)
        contexts = [r["matched_context"] for r, _ in self._obj_rows()]
        self.assertEqual(
            contexts, ["AcmeHomeScreen->BusinessPartner->btn_Cancel"])

    def test_file_path_is_node_folder(self):
        self._run("cancel")
        _, entry = self._obj_rows()[0]
        self.assertEqual(
            entry["file_path"], "acme/Repo/.objects/aphs/ver1/bpsc/cnl_")

    def test_xlsx_sheets_present(self):
        self._run("cancel")
        fd, path = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        try:
            github_search.write_xlsx(self.results, path)
            self.assertTrue(zipfile.is_zipfile(path))
            names = _xlsx_sheet_names(path)
            self.assertEqual(names, ["Xaml Results", "object Repo Results", "Results Guide"])
            header, rows = _xlsx_sheet_rows(path, 2)  # object Repo Results
            self.assertEqual(header, [
                "Repository", "Matched Term", "Object Chain",
                "Node Name", "Node Type"])
            self.assertNotIn("Score", header)
            # The Cancel element row round-trips with chain/name/type.
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row[1], "cancel")
            self.assertEqual(
                row[2], "AcmeHomeScreen->BusinessPartner->btn_Cancel")
            self.assertEqual(row[3], "btn_Cancel")
            self.assertEqual(row[4], "Element")
        finally:
            if os.path.exists(path):
                os.remove(path)

    def test_path_mode_emits_no_object_repository_rows(self):
        fetched = []
        self._install_tree(fetched)
        config = _config(search_input="cancel", search_mode="path")
        repo = {"name": "Repo", "id": 5,
                   "full_name": "acme/Repo",
                   "default_branch": "main"}
        github_search.process_repository(
            repo, 0, 1, config, {"Authorization": "Bearer x"},
            self.results, self.lock)
        # Path mode ignores .objects entirely: no object-repository rows and
        # no .metadata fetches.
        self.assertEqual(self._obj_rows(), [])
        self.assertEqual(fetched, [])


class WriteXlsxTests(unittest.TestCase):
    """Stdlib-only three-sheet .xlsx writer (valid ZIP of OOXML parts)."""

    def _path_record(self):
        """A non-object-repository (path-mode) result record."""
        return {
            "repository": "GoodRepo",
            "score": 10,
            "file_path": "acme/GoodRepo/reconciler.xaml",
            "match_reason": "term 'reconciler' equals segment 'reconciler'",
            "rows": [{
                "match_type": "path",
                "matched_term": "",
                "matched_context": "",
            }],
            "report": None,
        }

    def _or_record(self):
        """An object-repository result record (threaded node_name/node_type)."""
        return {
            "repository": "Repo",
            "score": 5,
            "file_path": "acme/Repo/.objects/aphs/ver1/bpsc/cnl_",
            "match_reason": "object-repository match: "
                            "AcmeHomeScreen->BusinessPartner->btn_Cancel",
            "rows": [{
                "match_type": "object-repository",
                "matched_term": "cancel",
                "matched_context":
                    "AcmeHomeScreen->BusinessPartner->btn_Cancel",
                "node_name": "btn_Cancel",
                "node_type": "Element",
            }],
            "report": {"object_repository": [{}]},
        }

    def _write(self, results):
        fd, path = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        returned = github_search.write_xlsx(results, path)
        self.assertEqual(returned, path)
        return path

    def test_empty_results_writes_nothing(self):
        self.assertIsNone(github_search.write_xlsx([], "ignored.xlsx"))
        self.assertFalse(os.path.exists("ignored.xlsx"))

    def test_valid_zip_with_expected_parts(self):
        path = self._write([self._path_record()])
        self.assertTrue(zipfile.is_zipfile(path))
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        for part in ("[Content_Types].xml", "_rels/.rels", "xl/workbook.xml",
                     "xl/_rels/workbook.xml.rels",
                     "xl/worksheets/sheet1.xml",
                     "xl/worksheets/sheet2.xml", "xl/worksheets/sheet3.xml"):
            self.assertIn(part, names)

    def test_three_sheets_named_and_ordered(self):
        path = self._write([self._path_record()])
        self.assertEqual(_xlsx_sheet_names(path),
                         ["Xaml Results", "object Repo Results", "Results Guide"])

    def test_mixed_results_partitioned_into_sheets(self):
        path = self._write([self._path_record(), self._or_record()])

        h1, rows1 = _xlsx_sheet_rows(path, 1)
        self.assertEqual(h1, [
            "Repository", "Score", "File Path", "Match Reason",
            "Match Type", "Matched Term", "Matched Context"])
        # Only the non-OR row is on Sheet 1.
        self.assertEqual(len(rows1), 1)
        self.assertEqual(rows1[0][0], "GoodRepo")
        self.assertEqual(rows1[0][1], "2")       # static path score
        self.assertEqual(rows1[0][4], "path")

        h2, rows2 = _xlsx_sheet_rows(path, 2)
        self.assertEqual(h2, [
            "Repository", "Matched Term", "Object Chain",
            "Node Name", "Node Type"])
        # Only the OR row is on Sheet 2 with the 5 designed columns (no Score).
        self.assertEqual(len(rows2), 1)
        self.assertEqual(rows2[0], [
            "Repo", "cancel",
            "AcmeHomeScreen->BusinessPartner->btn_Cancel",
            "btn_Cancel", "Element"])
        # Node Name is the last chain element.
        self.assertEqual(rows2[0][3], rows2[0][2].split("->")[-1])

    def test_path_mode_leaves_sheet2_header_only(self):
        path = self._write([self._path_record()])
        _h1, rows1 = _xlsx_sheet_rows(path, 1)
        self.assertEqual(len(rows1), 1)
        h2, rows2 = _xlsx_sheet_rows(path, 2)
        self.assertEqual(h2, [
            "Repository", "Matched Term", "Object Chain",
            "Node Name", "Node Type"])
        self.assertEqual(rows2, [])  # header-only, zero data rows

    def test_node_name_falls_back_to_last_chain_element(self):
        rec = self._or_record()
        rec["rows"][0]["node_name"] = None  # not threaded
        path = self._write([rec])
        _h2, rows2 = _xlsx_sheet_rows(path, 2)
        self.assertEqual(rows2[0][3], "btn_Cancel")

    def test_special_chars_and_unicode_roundtrip(self):
        rec = {
            "repository": "Repo & Co <x>",
            "score": 7,
            "file_path": 'grp/Repo/a & b/<node>/"quote".xaml',
            "match_reason": "selector <wnd app='x' /> & \"q\"",
            "rows": [{
                "match_type": "selector",
                "matched_term": "c\u00e9dille",  # non-ASCII
                "matched_context": "<wnd app='smartclient.exe' /> & more",
            }],
            "report": None,
        }
        path = self._write([rec])
        _h1, rows1 = _xlsx_sheet_rows(path, 1)
        self.assertEqual(rows1[0][0], "Repo & Co <x>")
        self.assertEqual(rows1[0][2], 'grp/Repo/a & b/<node>/"quote".xaml')
        self.assertEqual(rows1[0][3], "selector <wnd app='x' /> & \"q\"")
        self.assertEqual(rows1[0][5], "c\u00e9dille")
        self.assertEqual(rows1[0][6],
                         "<wnd app='smartclient.exe' /> & more")


# XAML whose PATH will not match "business partner" but whose CONTENT does
# (DisplayName "Open BusinessPartner"), used for the content-only Match Reason
# regression test.
_CONTENT_ONLY_XAML = """<?xml version="1.0" encoding="utf-8"?>
<Activity xmlns="http://schemas.microsoft.com/netfx/2009/xaml/activities"
          xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
          xmlns:ui="http://schemas.uipath.com/workflow/activities">
  <ui:InvokeWorkflowFile DisplayName="Open BusinessPartner"
                         WorkflowFileName="Flows/OpenBP.xaml" />
</Activity>
"""


class ContentOnlyMatchReasonTests(unittest.TestCase):
    """Match Reason is populated for content-only matches (fetch stubbed)."""

    def setUp(self):
        self._orig_get_repo_tree = github_search.get_repo_tree
        self._orig_fetch = github_search.fetch_file_text
        self.results = []
        self.lock = threading.Lock()

    def tearDown(self):
        github_search.get_repo_tree = self._orig_get_repo_tree
        github_search.fetch_file_text = self._orig_fetch

    def _run(self, search_input, xaml_path, xaml_text):
        def fake_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            return [{"type": "blob", "path": xaml_path}]

        def fake_fetch(api_url, repo, file_path, headers):
            if file_path == xaml_path:
                return xaml_text
            return None

        github_search.get_repo_tree = fake_tree
        github_search.fetch_file_text = fake_fetch

        config = _config(search_input=search_input, search_mode="content")
        repo = {"name": "Repo", "id": 5,
                   "full_name": "acme/Repo",
                   "default_branch": "main"}
        github_search.process_repository(
            repo, 0, 1, config, {"Authorization": "Bearer x"},
            self.results, self.lock)

    def test_content_only_match_populates_match_reason(self):
        # Path "Flows/Main.xaml" scores 0 for term "business partner", but the
        # DisplayName "Open BusinessPartner" matches the CONTENT -> the record's
        # Match Reason must describe the content hit (previously blank).
        self._run("business partner", "Flows/Main.xaml", _CONTENT_ONLY_XAML)

        self.assertEqual(len(self.results), 1)
        entry = self.results[0]
        reason = entry["match_reason"]
        self.assertTrue(reason)  # non-empty
        self.assertIn("term 'business partner' matched", reason)
        # Names the actual content match type and matched_context value.
        activity_rows = [r for r in entry["rows"]
                         if r["match_type"] == "Activity Reference"]
        self.assertTrue(activity_rows)
        context = activity_rows[0]["matched_context"]
        self.assertIn(context, reason)
        self.assertIn("'%s'" % context, reason)
        # It is a content reason, not a path reason.
        self.assertNotIn("in segment", reason)

    def test_path_match_reason_unchanged(self):
        # A path that DOES match keeps the exact render_match_reason wording,
        # proving path-match behaviour is byte-for-byte the same as before.
        self._run("business partner", "Business Partner/Main.xaml",
                  _CONTENT_ONLY_XAML)

        self.assertEqual(len(self.results), 1)
        reason = self.results[0]["match_reason"]
        _score, reason_parts = github_search.smart_match(
            "business partner", "Business Partner/Main.xaml")
        self.assertEqual(reason,
                         github_search.render_match_reason(reason_parts))
        self.assertIn("in segment", reason)  # path-style wording


class RenderContentMatchReasonTests(unittest.TestCase):
    """Unit behaviour of the render_content_match_reason helper."""

    def test_dedupes_identical_clauses(self):
        rows = [
            {"match_type": "Activity Reference", "matched_term": "cancel",
             "matched_context": "Click Cancel"},
            {"match_type": "Activity Reference", "matched_term": "cancel",
             "matched_context": "Click Cancel"},
        ]
        self.assertEqual(
            github_search.render_content_match_reason(rows),
            "term 'cancel' matched activity reference 'Click Cancel'")

    def test_joins_distinct_clauses_with_semicolon(self):
        rows = [
            {"match_type": "Activity", "matched_term": "cancel",
             "matched_context": "Click Cancel"},
            {"match_type": "selector", "matched_term": "cancel",
             "matched_context": "<btn name='Cancel' />"},
        ]
        self.assertEqual(
            github_search.render_content_match_reason(rows),
            "term 'cancel' matched activity 'Click Cancel'; "
            "term 'cancel' matched selector '<btn name='Cancel' />'")

    def test_path_row_is_skipped(self):
        rows = [{"match_type": "path", "matched_term": "",
                 "matched_context": ""}]
        self.assertEqual(github_search.render_content_match_reason(rows), "")


class ObjectRepoSheetUnaffectedTests(unittest.TestCase):
    """Regression: content-only Match Reason fix leaves Sheet 2 untouched."""

    def setUp(self):
        self._orig_get_repo_tree = github_search.get_repo_tree
        self._orig_fetch = github_search.fetch_file_text
        self.results = []
        self.lock = threading.Lock()

    def tearDown(self):
        github_search.get_repo_tree = self._orig_get_repo_tree
        github_search.fetch_file_text = self._orig_fetch

    def test_object_repo_records_and_xlsx_sheets_unchanged(self):
        def fake_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            blobs = [{"type": "blob", "path": p} for p in _OBJ_TREE]
            blobs.append({"type": "blob", "path": "Flows/Main.xaml"})
            return blobs

        def fake_fetch(api_url, repo, file_path, headers):
            if file_path in _OBJ_TREE:
                return _OBJ_TREE[file_path]
            if file_path == "Flows/Main.xaml":
                return _GOOD_XAML
            return None

        github_search.get_repo_tree = fake_tree
        github_search.fetch_file_text = fake_fetch

        config = _config(search_input="cancel", search_mode="content")
        repo = {"name": "Repo", "id": 5,
                   "full_name": "acme/Repo",
                   "default_branch": "main"}
        github_search.process_repository(
            repo, 0, 1, config, {"Authorization": "Bearer x"},
            self.results, self.lock)

        # The object-repository row keeps its exact "object-repository match:"
        # wording and chain context.
        obj_rows = [(r, e) for e in self.results for r in e["rows"]
                    if r["match_type"] == "object-repository"]
        self.assertEqual(len(obj_rows), 1)
        row, entry = obj_rows[0]
        self.assertEqual(
            row["matched_context"],
            "AcmeHomeScreen->BusinessPartner->btn_Cancel")
        self.assertEqual(
            entry["match_reason"],
            "object-repository match: "
            "AcmeHomeScreen->BusinessPartner->btn_Cancel")

        # The xlsx still has exactly the two correctly named sheets.
        fd, path = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        try:
            github_search.write_xlsx(self.results, path)
            self.assertEqual(_xlsx_sheet_names(path),
                             ["Xaml Results", "object Repo Results", "Results Guide"])
        finally:
            if os.path.exists(path):
                os.remove(path)


class NoThirdPartyImportsTests(unittest.TestCase):
    """Guard: github_search imports only the standard library."""

    def test_no_third_party_imports(self):
        import ast
        with open(github_search.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        stdlib = {
            "csv", "getpass", "json", "logging", "os", "re", "socket",
            "sys", "threading", "time", "urllib", "xml", "concurrent",
            "datetime", "zipfile",
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split(".")[0], stdlib)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    self.assertIn(node.module.split(".")[0], stdlib)


def _mk_xaml(display_names=(), invokes=()):
    """Build a minimal XAML with the given DisplayNames / invoked files."""
    body = "".join(
        '  <Sequence DisplayName="%s" />\n' % d for d in display_names)
    body += "".join(
        '  <ui:InvokeWorkflowFile WorkflowFileName="%s" />\n' % i
        for i in invokes)
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<Activity xmlns="http://schemas.microsoft.com/netfx/2009/xaml/'
            'activities" xmlns:ui="http://schemas.uipath.com/workflow/'
            'activities">\n' + body + '</Activity>\n')


_REC = "Customer Portal - Reconciler"
_CRM_FILE = _REC + "/Teststep/01 Navigate To Open CRMDesk.xaml"
_INVOKED = _REC + "\\Teststep\\01 Navigate To Open CRMDesk.xaml"


class MatchTypeClassificationTests(unittest.TestCase):
    """Activity vs Activity Reference; invoked-workflow vs -path."""

    def _score(self, terms, refs, file_path=None, path_score=0):
        return github_search.score_content(
            terms, refs, path_score, file_path=file_path)

    def test_activity_when_term_matches_xaml_basename(self):
        refs = {"display_names": ["01 Navigate To Open CRMDesk"]}
        total, rows, _ = self._score(["crm"], refs, _CRM_FILE)
        self.assertEqual([r["match_type"] for r in rows], ["Activity"])
        self.assertEqual(rows[0]["match_reason"],
                         "term 'crm' matched activity "
                         "'01 Navigate To Open CRMDesk'")

    def test_activity_reference_when_basename_does_not_match(self):
        refs = {"display_names": [
            "09 CRM Desk - Expand and Select the Billing Operations"]}
        path = _REC + "/Testcase/REG_TC_001_Adhoc_reconciling_EU.xaml"
        total, rows, _ = self._score(["crm"], refs, path)
        self.assertEqual([r["match_type"] for r in rows],
                         ["Activity Reference"])
        self.assertIn("matched activity reference '09 CRM Desk",
                      rows[0]["match_reason"])
        # No file_path -> safe default; totals identical across variants.
        t2, rows2, _ = self._score(["crm"], refs, None)
        self.assertEqual(rows2[0]["match_type"], "Activity Reference")
        self.assertEqual(total, t2)
        t3, _, _ = self._score(["crm"], {"display_names": [
            "09 CRM Desk - Expand and Select the Billing Operations"]},
            _CRM_FILE)
        self.assertEqual(t3, total)

    def test_invoked_workflow_vs_path(self):
        refs = {"invoked_workflows": [_INVOKED]}
        _, rows, _ = self._score(["crm", "reconciler"], refs)
        by_term = {r["matched_term"]: r for r in rows}
        self.assertEqual(by_term["crm"]["match_type"], "invoked-workflow")
        self.assertEqual(by_term["reconciler"]["match_type"],
                         "invoked-workflow-path")
        for r in rows:
            self.assertEqual(r["matched_context"], _INVOKED)
        self.assertEqual(by_term["crm"]["match_reason"],
                         "term 'crm' matched invoked-workflow '%s'"
                         % _INVOKED)
        self.assertEqual(by_term["reconciler"]["match_reason"],
                         "term 'reconciler' matched invoked-workflow-path "
                         "'%s'" % _INVOKED)

    def test_invoked_forward_slash_same(self):
        value = _INVOKED.replace("\\", "/")
        _, rows, _ = self._score(["crm", "reconciler"],
                                 {"invoked_workflows": [value]})
        self.assertEqual({r["matched_term"]: r["match_type"] for r in rows},
                         {"crm": "invoked-workflow",
                          "reconciler": "invoked-workflow-path"})

    def test_invoked_basename_wins_when_both_match(self):
        value = "CRM Flows\\Teststep\\Open CRMDesk.xaml"
        _, rows, _ = self._score(["crm"], {"invoked_workflows": [value]})
        self.assertEqual([r["match_type"] for r in rows],
                         ["invoked-workflow"])


class PathRowsContentModeTests(unittest.TestCase):
    """Per-term path rows in content mode and path-mode consistency."""

    def setUp(self):
        self._orig_get_repo_tree = github_search.get_repo_tree
        self._orig_fetch = github_search.fetch_file_text
        self.results = []
        self.lock = threading.Lock()
        self.fetched = []

    def tearDown(self):
        github_search.get_repo_tree = self._orig_get_repo_tree
        github_search.fetch_file_text = self._orig_fetch

    def _run(self, terms, tree, texts, mode="content"):
        def fake_tree(api_url, repo, headers):
            url = repo.get("full_name", "")
            return [{"type": "blob", "path": p} for p in tree]

        def fake_fetch(api_url, repo, file_path, headers):
            self.fetched.append(file_path)
            value = texts.get(file_path)
            if isinstance(value, Exception):
                raise value
            return value

        github_search.get_repo_tree = fake_tree
        github_search.fetch_file_text = fake_fetch
        repo = {"name": "Repo", "id": 5,
                   "full_name": "acme/Repo",
                   "default_branch": "main"}
        github_search.process_repository(
            repo, 0, 1, _config(search_input=terms, search_mode=mode),
            {"Authorization": "Bearer x"}, self.results, self.lock)
        return {e["file_path"][len("acme/Repo/"):]: e for e in self.results}

    def test_path_rows_before_content_rows_and_filled(self):
        xaml = _mk_xaml(display_names=["01 Navigate To Open CRMDesk"])
        by = self._run("reconciler,crm", [_CRM_FILE], {_CRM_FILE: xaml})
        entry = by[_CRM_FILE]
        types = [r["match_type"] for r in entry["rows"]]
        self.assertEqual(types, ["path", "path", "Activity"])
        path_rows = entry["rows"][:2]
        self.assertEqual(
            {(r["matched_term"], r["matched_context"]) for r in path_rows},
            {("reconciler", _REC), ("crm", "01 Navigate To Open CRMDesk.xaml")})
        for r in path_rows:
            self.assertTrue(r["match_reason"].startswith(
                "term '%s' " % r["matched_term"]))
            self.assertIn("in segment", r["match_reason"])
        # Record-level reason keeps the joined path wording.
        _s, parts = github_search.smart_match("reconciler,crm", _CRM_FILE)
        self.assertEqual(entry["match_reason"],
                         github_search.render_match_reason(parts))
        self.assertIsNotNone(entry["report"])
        # Score invariance: path score + capped content bonus (5 + 5 + 5).
        self.assertEqual(entry["score"], 7)  # highest static row score (Activity)

    def test_static_scores_for_path_only_and_content_only(self):
        other = _REC + "/Teststep/04 Submit MoneyTransfer Form.xaml"
        by = self._run(
            "reconciler,crm", [other, "Flows/Main.xaml"],
            {other: _mk_xaml(), "Flows/Main.xaml": _mk_xaml(
                display_names=["Open CRM Desk"])})
        self.assertEqual(by[other]["score"], 2)
        self.assertEqual([r["match_type"] for r in by[other]["rows"]],
                         ["path"])
        self.assertEqual(by["Flows/Main.xaml"]["score"], 5)
        self.assertEqual([r["match_type"]
                          for r in by["Flows/Main.xaml"]["rows"]],
                         ["Activity Reference"])
        p_score, parts = github_search.smart_match("reconciler,crm", other)
        self.assertEqual(p_score, 5)

    def test_non_xaml_files_get_path_rows_without_fetch(self):
        tree = ["Testdata/Reconciler.xlsx", "Testdata/Reconciler_Sheet.json",
                "src/BusinessPartnerHelper.java", "Testdata/Other.xlsx"]
        by = self._run("reconciler,business partner", tree, {})
        self.assertEqual(self.fetched, [])
        self.assertEqual(set(by), {"Testdata/Reconciler.xlsx",
                                   "Testdata/Reconciler_Sheet.json",
                                   "src/BusinessPartnerHelper.java"})
        for entry in by.values():
            self.assertIsNone(entry["report"])
            self.assertEqual([r["match_type"] for r in entry["rows"]],
                             ["path"])
            self.assertTrue(entry["rows"][0]["matched_term"])
            self.assertTrue(entry["rows"][0]["matched_context"])
        self.assertEqual(
            by["Testdata/Reconciler.xlsx"]["rows"][0]["matched_term"],
            "reconciler")

    def test_candidate_fetch_none_still_yields_path_rows(self):
        hit = _REC + "/Teststep/04 Submit.xaml"
        miss = "Flows/Main.xaml"
        by = self._run("reconciler", [hit, miss], {})
        self.assertEqual(set(by), {hit})
        self.assertIsNone(by[hit]["report"])
        self.assertEqual(by[hit]["rows"][0]["match_type"], "path")
        self.assertEqual(by[hit]["rows"][0]["matched_term"], "reconciler")

    def test_candidate_fetch_error_still_yields_path_rows(self):
        hit = _REC + "/Teststep/04 Submit.xaml"
        miss = "Flows/Main.xaml"
        err = GitHubAPIError("boom")
        by = self._run("reconciler", [hit, miss], {hit: err, miss: err})
        self.assertEqual(set(by), {hit})
        self.assertIsNone(by[hit]["report"])

    def test_exclusion_and_sidecar_produce_no_rows(self):
        tree = [".objects/Reconciler/x.xlsx", "Reconciler/a.xaml.json",
                "Reconciler/a.xaml.svg", ".hidden/Reconciler.xlsx"]
        by = self._run("reconciler", tree, {})
        self.assertEqual(by, {})
        self.assertEqual(self.fetched, [])

    def test_zone_identifier_helper(self):
        for p in ("a/docker-compose.yml:Zone.Identifier",
                  "a/docker-compose.yml\uf03aZone.Identifier",
                  "x.png:zone.identifier", "a/b/Zone.Identifier",
                  "a/Main.xaml.json", "a/Main.xaml.svg"):
            self.assertTrue(github_search._is_junk_artifact(p), p)
        for p in ("a/docker-compose.yml", "a/zone.txt",
                  "a/myzoneidentifier.yml"):
            self.assertFalse(github_search._is_junk_artifact(p), p)
        self.assertTrue(github_search._is_uipath_sidecar("a/Main.xaml.json"))

    def test_zone_identifier_files_dropped_in_content_mode(self):
        tree = ["docker-compose.yml", "docker-compose.yml\uf03aZone.Identifier",
                "notes.yml:Zone.Identifier"]
        by = self._run("yml", tree, {})
        self.assertEqual(list(by), ["docker-compose.yml"])
        self.assertEqual(self.fetched, [])

    def test_path_mode_branch_matches_content_path_rows(self):
        by = self._run("reconciler,crm", [_CRM_FILE], {}, mode="path")
        entry = by[_CRM_FILE]
        self.assertIsNone(entry["report"])
        self.assertEqual([r["match_type"] for r in entry["rows"]],
                         ["path", "path"])
        self.assertEqual({r["matched_term"] for r in entry["rows"]},
                         {"reconciler", "crm"})
        for r in entry["rows"]:
            self.assertTrue(r["matched_context"])
        _s, parts = github_search.smart_match("reconciler,crm", _CRM_FILE)
        self.assertEqual(entry["match_reason"],
                         github_search.render_match_reason(parts))

    def test_build_path_rows_across_segments_and_reason_join(self):
        _s, parts = github_search.smart_match(
            "business partner", "Business/Partner/x.xaml")
        rows = github_search._build_path_rows(parts)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["matched_context"], "Business/Partner")
        self.assertEqual(rows[0]["match_reason"],
                         github_search.render_match_reason(parts))

    def test_xlsx_sheet1_path_row_has_term_and_context(self):
        xaml = _mk_xaml(display_names=["01 Navigate To Open CRMDesk"])
        self._run("reconciler,crm", [_CRM_FILE], {_CRM_FILE: xaml})
        fd, out = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        try:
            github_search.write_xlsx(self.results, out)
            _h, data = _xlsx_sheet_rows(out, 1)
        finally:
            os.remove(out)
        path_rows = [r for r in data if r[4] == "path"]
        self.assertEqual(len(path_rows), 2)
        for r in path_rows:
            self.assertTrue(r[5])
            self.assertTrue(r[6])
        self.assertEqual(data[0][4], "Activity")  # score 7 sorts first


def _read_part(path, name):
    with zipfile.ZipFile(path) as zf:
        return zf.read(name).decode("utf-8")


def _guide_cells(path):
    """Return {cell_ref: (text, is_numeric)} for sheet3 (Results Guide)."""
    with zipfile.ZipFile(path) as zf:
        root = ET.fromstring(zf.read("xl/worksheets/sheet3.xml"))
    cells = {}
    for elem in root.iter():
        if _xlsx_localname(elem.tag) != "c":
            continue
        text = ""
        for child in elem.iter():
            if _xlsx_localname(child.tag) in ("t", "v") and child.text:
                text = child.text
        cells[elem.attrib["r"]] = (text, elem.attrib.get("t") is None)
    return cells


def _row(match_type, term="t", context="c"):
    return {"match_type": match_type, "matched_term": term,
            "matched_context": context, "match_reason": "r"}


def _rec(repo, file_path, rows, score=99):
    return {"repository": repo, "score": score, "file_path": file_path,
            "match_reason": "r", "rows": rows, "report": None}


class _XlsxTmpMixin(object):
    def _write(self, results, **kwargs):
        fd, path = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        github_search.write_xlsx(results, path, **kwargs)
        return path


class StaticScoreTests(_XlsxTmpMixin, unittest.TestCase):
    """Static per-Match-Type scores, Sheet 1 per-row score and sort order."""

    def test_match_type_scores_constant(self):
        self.assertEqual(list(github_search.MATCH_TYPE_SCORES.items()), [
            ("Activity", 7), ("invoked-workflow", 6),
            ("Activity Reference", 5), ("argument", 4),
            ("invoked-workflow-path", 3), ("path", 2), ("selector", 1)])
        self.assertEqual(list(github_search.MATCH_TYPE_MEANINGS),
                         list(github_search.MATCH_TYPE_SCORES))

    def test_static_score_unknown_is_zero(self):
        for bad in ("nope", None, "object-repository", ""):
            self.assertEqual(github_search.static_score(bad), 0)

    def test_every_row_score_equals_static_score(self):
        types = list(github_search.MATCH_TYPE_SCORES) + ["bogus"]
        rec = _rec("P", "a/b.xaml", [_row(t, term=t) for t in types])
        path = self._write([rec])
        _h, rows = _xlsx_sheet_rows(path, 1)
        self.assertEqual(len(rows), 8)
        for r in rows:
            self.assertEqual(r[1], str(github_search.static_score(r[4])))
        # Score cells are numeric (no t attribute).
        xml = _read_part(path, "xl/worksheets/sheet1.xml")
        self.assertIn('<c r="B2"><v>', xml)

    def test_file_with_mixed_types_shows_different_scores(self):
        rec = _rec("P", "a/b.xaml", [_row("path"), _row("Activity"),
                                     _row("selector")])
        path = self._write([rec])
        _h, rows = _xlsx_sheet_rows(path, 1)
        self.assertEqual([(r[4], r[1]) for r in rows],
                         [("Activity", "7"), ("path", "2"), ("selector", "1")])

    def test_sheet1_sorted_desc_with_case_insensitive_tiebreaks(self):
        results = [
            _rec("beta", "z.xaml", [_row("path", "x")]),
            _rec("Alpha", "b.xaml", [_row("path", "Banana")]),
            _rec("Alpha", "b.xaml", [_row("path", "apple")]),
            _rec("alpha", "A.xaml", [_row("path", "zzz")]),
            _rec("beta", "y.xaml", [_row("Activity", "q")]),
            _rec("beta", "y.xaml", [_row("selector", "q")]),
        ]
        path = self._write(results)
        _h, rows = _xlsx_sheet_rows(path, 1)
        self.assertEqual(
            [(r[1], r[0], r[2], r[5]) for r in rows],
            [("7", "beta", "y.xaml", "q"),
             ("2", "alpha", "A.xaml", "zzz"),
             ("2", "Alpha", "b.xaml", "apple"),
             ("2", "Alpha", "b.xaml", "Banana"),
             ("2", "beta", "z.xaml", "x"),
             ("1", "beta", "y.xaml", "q")])
        path2 = self._write(list(reversed(results)))
        self.assertEqual(_read_part(path, "xl/worksheets/sheet1.xml"),
                         _read_part(path2, "xl/worksheets/sheet1.xml"))

    def test_record_and_json_score_is_highest_row_score(self):
        xaml = _mk_xaml(display_names=["01 Navigate To Open CRMDesk"])
        results = []
        orig = (github_search.get_repo_tree, github_search.fetch_file_text)
        self.addCleanup(lambda: setattr(github_search, "get_repo_tree",
                                        orig[0]))
        self.addCleanup(lambda: setattr(github_search, "fetch_file_text",
                                        orig[1]))
        github_search.get_repo_tree = lambda a, r, h: [
            {"type": "blob", "path": _CRM_FILE},
            {"type": "blob", "path": "notes/reconciler.txt"}]
        github_search.fetch_file_text = lambda g, p, f, h: xaml
        repo = {"name": "Repo", "id": 5, "full_name": "acme/Repo",
                   "default_branch": "main"}
        github_search.process_repository(
            repo, 0, 1, _config(search_input="reconciler,crm",
                                   search_mode="content"),
            {"Authorization": "Bearer x"}, results, threading.Lock())
        by = {e["file_path"]: e for e in results}
        entry = by["acme/Repo/" + _CRM_FILE]
        self.assertEqual(entry["score"], 7)
        self.assertEqual(entry["report"]["score"], 7)
        txt = by["acme/Repo/notes/reconciler.txt"]
        self.assertEqual(txt["score"], 2)
        self.assertIsNone(txt["report"])
        # JSON keeps its keys and filename convention.
        self.assertEqual(
            set(entry["report"]),
            {"repository", "file_path", "score", "default_branch",
             "matched_terms"} | set(github_search._REPORT_ARRAY_KEYS))
        self.assertEqual(github_search.json_path_for("/x/out.xlsx"),
                         os.path.splitext("/x/out.xlsx")[0] + ".json")

    def test_write_xlsx_without_search_terms_backward_compatible(self):
        path = self._write([_rec("P", "a.xaml", [_row("path")])])
        self.assertEqual(_xlsx_sheet_names(path)[0], "Xaml Results")
        self.assertEqual(_guide_cells(path)["B2"][0], "")


class ResultsGuideSheetTests(_XlsxTmpMixin, unittest.TestCase):
    """Third sheet 'Results Guide' content and OOXML wiring."""

    def test_three_sheets_in_order_and_parts_valid(self):
        path = self._write([_rec("P", "a.xaml", [_row("path")])])
        self.assertEqual(_xlsx_sheet_names(path),
                         ["Xaml Results", "object Repo Results",
                          "Results Guide"])
        with zipfile.ZipFile(path) as zf:
            self.assertIsNone(zf.testzip())
            self.assertIn("xl/worksheets/sheet3.xml", zf.namelist())
            for name in zf.namelist():
                ET.fromstring(zf.read(name))
        self.assertIn("/xl/worksheets/sheet3.xml",
                      _read_part(path, "[Content_Types].xml"))
        self.assertIn('Id="rId3"',
                      _read_part(path, "xl/_rels/workbook.xml.rels"))
        wb = _read_part(path, "xl/workbook.xml")
        self.assertIn('sheetId="3" r:id="rId3"', wb)

    def test_guide_content(self):
        path = self._write([_rec("P", "a.xaml", [_row("path")])],
                           search_terms=" Reconciler ,CRM,, Business Partner ,")
        c = _guide_cells(path)
        self.assertEqual(c["A1"][0], "Search Configuration")
        self.assertEqual(c["B1"][0], "Value")
        self.assertEqual(c["A2"][0], "Search Terms Used")
        self.assertEqual(c["B2"][0], "Reconciler, CRM, Business Partner")
        self.assertNotIn("A3", c)
        self.assertEqual([c["A4"][0], c["B4"][0], c["C4"][0]],
                         ["Match Type", "Score", "Meaning"])
        expected = [
            ("Activity", "7", "Search term matched the XAML/activity filename"),
            ("invoked-workflow", "6",
             "Search term matched an invoked XAML filename"),
            ("Activity Reference", "5",
             "Search term matched workflow content within the XAML"),
            ("argument", "4",
             "Search term matched an argument name or value"),
            ("invoked-workflow-path", "3",
             "Search term matched the path/folder of an invoked workflow"),
            ("path", "2", "Search term matched a file path or folder name"),
            ("selector", "1",
             "Search term matched selector content within the XAML"),
        ]
        for i, (mt, score, meaning) in enumerate(expected):
            r = 5 + i
            self.assertEqual(c["A%d" % r][0], mt)
            self.assertEqual(c["B%d" % r], (score, True))  # numeric cell
            self.assertEqual(c["C%d" % r][0], meaning)
        self.assertNotIn("A12", c)

    def test_guide_terms_from_list(self):
        path = self._write([_rec("P", "a.xaml", [_row("path")])],
                           search_terms=["a", " B "])
        self.assertEqual(_guide_cells(path)["B2"][0], "a, B")

    def test_empty_results_write_nothing(self):
        self.assertIsNone(github_search.write_xlsx(
            [], "ignored_guide.xlsx", search_terms="x"))
        self.assertFalse(os.path.exists("ignored_guide.xlsx"))


class Sheet2OrderRegressionTests(_XlsxTmpMixin, unittest.TestCase):
    """Sheet 2 rows/order are unchanged by the static scoring model."""

    def _or(self, repo, score, term, chain):
        node = chain.split("->")[-1]
        return {"repository": repo, "score": score,
                "file_path": "acme/%s/.objects/%s" % (repo, node),
                "match_reason": "object-repository match: " + chain,
                "rows": [{"match_type": "object-repository",
                          "matched_term": term, "matched_context": chain,
                          "node_name": node, "node_type": "Element"}],
                "report": {"object_repository": [{}]}}

    def test_sheet2_order_independent_of_non_or_scores(self):
        ors = [self._or("A", 5, "ok", "App->Scr->btn_OK"),
               self._or("B", 10, "cancel", "App->Scr->cancel"),
               self._or("A", 2, "ok", "App->Scr->btn_OK2"),
               self._or("B", 5, "partner", "App->Scr->Partner")]
        # Row ORDER is still driven by the (hidden) record score, exactly as
        # before; the Score column itself is no longer written to Sheet 2.
        expected = [
            ["B", "cancel", "App->Scr->cancel", "cancel", "Element"],
            ["A", "ok", "App->Scr->btn_OK", "btn_OK", "Element"],
            ["B", "partner", "App->Scr->Partner", "Partner", "Element"],
            ["A", "ok", "App->Scr->btn_OK2", "btn_OK2", "Element"],
        ]
        for non_or_scores in ((), (1, 99), (7, 7, 2)):
            non_or = [_rec("N%d" % i, "n%d.xaml" % i, [_row("Activity")],
                           score=s) for i, s in enumerate(non_or_scores)]
            results = non_or[:1] + ors + non_or[1:]
            # Same stable sort run_search applies.
            results.sort(key=lambda x: x["score"], reverse=True)
            path = self._write(results)
            _h, rows2 = _xlsx_sheet_rows(path, 2)
            self.assertEqual(rows2, expected)

    def test_run_search_sheet2_matches_collected_records_order(self):
        orig = (github_search.get_repositories, github_search.get_repo_tree,
                github_search.fetch_file_text)

        def restore():
            (github_search.get_repositories, github_search.get_repo_tree,
             github_search.fetch_file_text) = orig
        self.addCleanup(restore)
        github_search.get_repositories = lambda g, u, h, **k: [
            {"name": "R1", "id": 1, "full_name": "acme/R1",
             "default_branch": "main"},
            {"name": "R2", "id": 2, "full_name": "acme/R2",
             "default_branch": "main"}]
        github_search.get_repo_tree = lambda a, r, h: (
            [{"type": "blob", "path": p} for p in _OBJ_TREE]
            + [{"type": "blob", "path": "Flows/cancel.xaml"}])
        github_search.fetch_file_text = lambda g, p, f, h: (
            _OBJ_TREE[f] if f in _OBJ_TREE else _GOOD_XAML)
        cfg = _config(search_input="cancel,business partner",
                      search_mode="content", max_threads=1,
                      max_file_threads=1)
        results = github_search.run_search(cfg)
        or_recs = [r for r in results
                   if r["rows"][0]["match_type"] == "object-repository"]
        self.assertTrue(or_recs)
        scores = [r["score"] for r in or_recs]
        self.assertEqual(scores, sorted(scores, reverse=True))
        path = self._write(results)
        _h, rows2 = _xlsx_sheet_rows(path, 2)
        self.assertEqual(
            [(r[0], r[1], r[2]) for r in rows2],
            [(r["repository"], r["rows"][0]["matched_term"],
              r["rows"][0]["matched_context"]) for r in or_recs])


class IncludeDotfilesConfigTests(unittest.TestCase):

    def _load(self, **extra):
        env = {"GITHUB_TOKEN": "tok", "GITHUB_OWNER": "1", "SEARCH_TERMS": "yml"}
        env.update(extra)
        return github_search.load_config(env=env, is_tty=False)

    def test_unset_defaults_to_empty(self):
        self.assertEqual(self._load().include_dotfiles, frozenset())

    def test_empty_disables(self):
        self.assertEqual(self._load(INCLUDE_DOTFILES="").include_dotfiles,
                         frozenset())

    def test_list_is_normalized_and_replaces_default(self):
        cfg = self._load(INCLUDE_DOTFILES="A.yml, .b.yml, ,")
        self.assertEqual(cfg.include_dotfiles, frozenset({"a.yml", ".b.yml"}))

    def test_config_default_is_empty(self):
        self.assertEqual(_config().include_dotfiles, frozenset())


class IncludeDotfilesExclusionTests(unittest.TestCase):

    ALLOW = frozenset({".travis.yml"})

    def _excluded(self, path, allow=ALLOW, names=frozenset()):
        return github_search.path_is_excluded(
            github_search.segment_path(path), names, True, allow)

    def test_allowed_when_listed(self):
        self.assertFalse(self._excluded(".travis.yml"))
        self.assertFalse(self._excluded("project/.travis.yml"))

    def test_excluded_when_allow_list_empty(self):
        self.assertTrue(self._excluded(".travis.yml", allow=frozenset()))

    def test_dot_folders_still_excluded(self):
        self.assertTrue(self._excluded(".git/.travis.yml"))
        self.assertTrue(self._excluded(".objects/x/.travis.yml"))

    def test_unlisted_dotfile_excluded(self):
        self.assertTrue(self._excluded(".gitignore"))

    def test_case_insensitive(self):
        self.assertFalse(self._excluded(".Travis.YML"))

    def test_exclude_names_still_win(self):
        self.assertTrue(self._excluded(".travis.yml",
                                       names={"travis.yml"}))

    def test_tokens_match_leading_dot_name(self):
        for term in ("yml", "travis", "trav"):
            score, _ = github_search._smart_match(
                term, "booking/.travis.yml", set(), True, self.ALLOW)
            self.assertGreater(score, 0, term)


class IncludeDotfilesProcessRepositoryTests(unittest.TestCase):

    TREE = [".travis.yml", "config/db.yml", ".git/config",
            ".git/.travis.yml"]

    def setUp(self):
        self._orig_get_repo_tree = github_search.get_repo_tree
        self._orig_fetch = github_search.fetch_file_text
        self.addCleanup(self._restore)
        self.fetched = []

        github_search.get_repo_tree = lambda a, r, h: [
            {"type": "blob", "path": p} for p in self.TREE]

        def fake_fetch(api_url, repo, file_path, headers):
            self.fetched.append(file_path)
            return None

        github_search.fetch_file_text = fake_fetch

    def _restore(self):
        github_search.get_repo_tree = self._orig_get_repo_tree
        github_search.fetch_file_text = self._orig_fetch

    def _run(self, term, **cfg):
        results = []
        config = _config(search_input=term, search_mode="content", **cfg)
        repo = {"name": "booking", "id": 7,
                   "full_name": "x/booking",
                   "default_branch": "main"}
        github_search.process_repository(
            repo, 0, 1, config, {"Authorization": "Bearer x"},
            results, threading.Lock())
        return results

    def test_dotfile_row_present_and_dotfolders_absent(self):
        results = self._run("yml",
                            include_dotfiles=frozenset({".travis.yml"}))
        paths = sorted(r["file_path"] for r in results)
        self.assertEqual(paths, ["x/booking/.travis.yml",
                                 "x/booking/config/db.yml"])
        for r in results:
            self.assertEqual(r["score"], 2)
            self.assertEqual([x["match_type"] for x in r["rows"]], ["path"])

    def test_empty_allow_list_drops_dotfile(self):
        results = self._run("yml")
        self.assertEqual([r["file_path"] for r in results],
                         ["x/booking/config/db.yml"])

    def test_other_terms_match_dotfile(self):
        for term in ("travis", "trav"):
            results = self._run(
                term, include_dotfiles=frozenset({".travis.yml"}))
            self.assertEqual([r["file_path"] for r in results],
                             ["x/booking/.travis.yml"], term)
            self.assertEqual(results[0]["rows"][0]["match_type"], "path")

    def test_no_content_fetch_for_dotfile(self):
        self._run("yml", include_dotfiles=frozenset({".travis.yml"}))
        self.assertNotIn(".travis.yml", self.fetched)


# ---------------------------------------------------------------------------
# GitHub-specific API behaviour (hermetic: _do_get / get_request are stubbed)
# ---------------------------------------------------------------------------
class _Headers(dict):
    """Minimal stand-in for http.client.HTTPMessage (case-sensitive get)."""


class GetAllPagesTests(unittest.TestCase):
    """get_all_pages follows GitHub's Link rel="next" header."""

    def setUp(self):
        self._orig = github_search._do_get
        self.addCleanup(lambda: setattr(github_search, "_do_get", self._orig))

    def test_follows_link_next_until_absent(self):
        pages = {
            "https://api.example/orgs/acme/repos?type=all&per_page=100": (
                200, b'[{"n": 1}, {"n": 2}]', _Headers(Link=(
                    '<https://api.example/next?page=2>; rel="next", '
                    '<https://api.example/next?page=2>; rel="last"'))),
            "https://api.example/next?page=2": (
                200, b'[{"n": 3}]', _Headers()),
        }
        seen = []

        def fake(url, headers):
            seen.append(url)
            return pages[url]

        github_search._do_get = fake
        data = github_search.get_all_pages(
            "https://api.example/orgs/acme/repos?type=all", {})
        self.assertEqual([d["n"] for d in data], [1, 2, 3])
        self.assertEqual(len(seen), 2)

    def test_404_raises(self):
        github_search._do_get = lambda url, headers: (404, b"", _Headers())
        with self.assertRaises(GitHubAPIError):
            github_search.get_all_pages("https://api.example/users/x/repos",
                                        {})


class GetRepositoriesTests(unittest.TestCase):
    """Owner type decides the listing endpoint; forks/archived are filtered."""

    REPOS = [
        {"name": "a", "full_name": "acme/a", "fork": False, "archived": False},
        {"name": "b", "full_name": "acme/b", "fork": True, "archived": False},
        {"name": "c", "full_name": "acme/c", "fork": False, "archived": True},
    ]

    def setUp(self):
        orig = (github_search.get_request, github_search.get_all_pages)
        self.addCleanup(lambda: (
            setattr(github_search, "get_request", orig[0]),
            setattr(github_search, "get_all_pages", orig[1])))
        self.listed = []

        def fake_pages(url, headers):
            self.listed.append(url)
            return list(self.REPOS)

        github_search.get_all_pages = fake_pages

    def _stub_request(self, account_type, login=None):
        def fake(url, headers):
            if url.endswith("/user"):
                if login is None:
                    raise GitHubAPIError("HTTP 403")
                return {"login": login}
            return {"type": account_type}
        github_search.get_request = fake

    def test_organization_uses_orgs_endpoint(self):
        self._stub_request("Organization")
        repos = github_search.get_repositories(
            "acme", "https://api.example", {"Authorization": "Bearer x"})
        self.assertEqual(self.listed,
                         ["https://api.example/orgs/acme/repos?type=all"])
        # Forks skipped by default, archived kept.
        self.assertEqual([r["name"] for r in repos], ["a", "c"])

    def test_token_owner_lists_private_repos(self):
        self._stub_request("User", login="Acme")
        github_search.get_repositories(
            "acme", "https://api.example", {"Authorization": "Bearer x"})
        self.assertEqual(self.listed, [
            "https://api.example/user/repos?affiliation=owner&visibility=all"])

    def test_other_user_uses_public_listing(self):
        self._stub_request("User", login=None)
        github_search.get_repositories(
            "acme", "https://api.example", {"Authorization": "Bearer x"})
        self.assertEqual(self.listed,
                         ["https://api.example/users/acme/repos?type=owner"])

    def test_anonymous_never_calls_user_endpoint(self):
        calls = []

        def fake(url, headers):
            calls.append(url)
            return {"type": "User"}
        github_search.get_request = fake
        github_search.get_repositories("acme", "https://api.example", {})
        self.assertEqual(calls, ["https://api.example/users/acme"])

    def test_include_forks_and_exclude_archived(self):
        self._stub_request("Organization")
        repos = github_search.get_repositories(
            "acme", "https://api.example", {}, include_forks=True,
            include_archived=False)
        self.assertEqual([r["name"] for r in repos], ["a", "b"])


class GetRepoTreeTests(unittest.TestCase):

    def setUp(self):
        self._orig = github_search.get_request
        self.addCleanup(
            lambda: setattr(github_search, "get_request", self._orig))

    def test_uses_default_branch_recursive_tree(self):
        seen = []

        def fake(url, headers):
            seen.append(url)
            return {"tree": [{"path": "Main.xaml", "type": "blob"}],
                    "truncated": False}
        github_search.get_request = fake
        tree = github_search.get_repo_tree(
            "https://api.example",
            {"full_name": "acme/bots", "default_branch": "release/1.0"}, {})
        self.assertEqual(tree, [{"path": "Main.xaml", "type": "blob"}])
        self.assertEqual(seen, [
            "https://api.example/repos/acme/bots/git/trees/"
            "release%2F1.0?recursive=1"])

    def test_truncated_tree_warns(self):
        github_search.get_request = lambda url, headers: {
            "tree": [], "truncated": True}
        with self.assertLogs("github_search", level="WARNING"):
            github_search.get_repo_tree(
                "https://api.example",
                {"full_name": "acme/big", "default_branch": "main"}, {})


class DoGetTests(unittest.TestCase):
    """Status handling of _do_get with urlopen stubbed."""

    def setUp(self):
        self._orig_open = github_search.urllib.request.urlopen
        self._orig_sleep = github_search.time.sleep
        self.sleeps = []
        github_search.time.sleep = self.sleeps.append
        self.addCleanup(self._restore)

    def _restore(self):
        github_search.urllib.request.urlopen = self._orig_open
        github_search.time.sleep = self._orig_sleep

    @staticmethod
    def _http_error(code, headers=None):
        import email.message
        msg = email.message.Message()
        for k, v in (headers or {}).items():
            msg[k] = v
        return github_search.urllib.error.HTTPError(
            "https://api.example/x", code, "err", msg, None)

    def test_409_empty_repo_is_returned_then_raised(self):
        def fake(req, timeout):
            raise self._http_error(409)
        github_search.urllib.request.urlopen = fake
        status, body, _ = github_search._do_get("https://api.example/x", {})
        self.assertEqual(status, 409)
        with self.assertRaises(GitHubAPIError):
            github_search._check_status(status, "https://api.example/x")

    def test_secondary_rate_limit_waits_then_succeeds(self):
        calls = []

        class Resp:
            headers = _Headers()

            def getcode(self):
                return 200

            def read(self):
                return b"[]"

        def fake(req, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise self._http_error(403, {"Retry-After": "3"})
            return Resp()
        github_search.urllib.request.urlopen = fake
        status, body, _ = github_search._do_get("https://api.example/x", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.sleeps, [3.0])

    def test_long_primary_rate_limit_aborts(self):
        import time as _time
        reset = str(int(_time.time()) + 3600)

        def fake(req, timeout):
            raise self._http_error(403, {"X-RateLimit-Remaining": "0",
                                         "X-RateLimit-Reset": reset})
        github_search.urllib.request.urlopen = fake
        with self.assertRaises(GitHubAPIError) as cm:
            github_search._do_get("https://api.example/x", {})
        self.assertIn("rate limit", str(cm.exception))
        self.assertEqual(self.sleeps, [])

    def test_plain_403_is_not_retried(self):
        def fake(req, timeout):
            raise self._http_error(403)
        github_search.urllib.request.urlopen = fake
        status, _, _ = github_search._do_get("https://api.example/x", {})
        self.assertEqual(status, 403)
        self.assertEqual(self.sleeps, [])


class BuildHeadersTests(unittest.TestCase):

    def test_token_sent_as_bearer_with_user_agent(self):
        h = github_search.build_headers("abc")
        self.assertEqual(h["Authorization"], "Bearer abc")
        self.assertIn("User-Agent", h)
        self.assertEqual(h["Accept"], "application/vnd.github+json")

    def test_anonymous_has_no_authorization(self):
        self.assertNotIn("Authorization", github_search.build_headers(""))


class GitHubConfigTests(unittest.TestCase):

    BASE = {"GITHUB_OWNER": "acme", "SEARCH_TERMS": "Cancel"}

    def _load(self, **extra):
        env = dict(self.BASE)
        env.update(extra)
        return github_search.load_config(env=env, is_tty=False)

    def test_token_is_optional(self):
        with self.assertLogs("github_search", level="WARNING"):
            cfg = self._load()
        self.assertEqual(cfg.token, "")

    def test_owner_is_required(self):
        with self.assertRaises(ConfigError):
            github_search.load_config(env={"SEARCH_TERMS": "x"},
                                      is_tty=False)

    def test_api_url_default_and_override(self):
        self.assertEqual(self._load(GITHUB_TOKEN="t").api_url,
                         "https://api.github.com")
        cfg = self._load(GITHUB_TOKEN="t",
                         GITHUB_API_URL="https://ghe.example/api/v3/")
        self.assertEqual(cfg.api_url, "https://ghe.example/api/v3")

    def test_fork_and_archive_flags(self):
        cfg = self._load(GITHUB_TOKEN="t")
        self.assertFalse(cfg.include_forks)
        self.assertTrue(cfg.include_archived)
        cfg = self._load(GITHUB_TOKEN="t", INCLUDE_FORKS="true",
                         INCLUDE_ARCHIVED="no")
        self.assertTrue(cfg.include_forks)
        self.assertFalse(cfg.include_archived)

    def test_invalid_bool_falls_back(self):
        with self.assertLogs("github_search", level="WARNING"):
            cfg = self._load(GITHUB_TOKEN="t", INCLUDE_FORKS="maybe")
        self.assertFalse(cfg.include_forks)


class StepSummaryTests(unittest.TestCase):

    def _results(self):
        return [
            {"repository": "bots", "file_path": "acme/bots/A|B.xaml",
             "score": 7, "match_reason": "",
             "rows": [{"match_type": "Activity", "matched_term": "cancel",
                       "matched_context": "Cancel Order"}]},
            {"repository": "bots", "file_path": "acme/bots/.objects/x",
             "score": 10, "match_reason": "",
             "rows": [{"match_type": "object-repository",
                       "matched_term": "cancel",
                       "matched_context": "App->Screen->btn_Cancel",
                       "node_name": "btn_Cancel", "node_type": "Element"}]},
        ]

    def test_writes_markdown_tables(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "summary.md")
            github_search.write_step_summary(
                self._results(), path, owner="acme", search_terms="Cancel")
            text = open(path, encoding="utf-8").read()
        self.assertIn("**Matching files:** 1 (1 rows)", text)
        self.assertIn("**Object Repository matches:** 1", text)
        self.assertIn("`acme/bots/A\\|B.xaml`", text)
        self.assertIn("App->Screen->btn_Cancel", text)

    def test_no_path_is_a_no_op(self):
        self.assertIsNone(github_search.write_step_summary(
            self._results(), ""))

    def test_no_matches_message(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "summary.md")
            github_search.write_step_summary([], path, owner="acme")
            self.assertIn("No matches found.",
                          open(path, encoding="utf-8").read())


if __name__ == "__main__":
    unittest.main()
