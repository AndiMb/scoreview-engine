"""Unit tests for check-deps.py: redirect handling (issue #39) and
upstream_acknowledged (issue #45), resolving an emscripten port without
an emscripten tag, narrowing NVD matches to the CVE's own configuration
(issue #61). Offline.

    python3 tools/test_check_deps.py
"""

import base64
import contextlib
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

_spec = importlib.util.spec_from_file_location("check_deps", pathlib.Path(__file__).with_name("check-deps.py"))
check_deps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_deps)


class RedirectCredentials(unittest.TestCase):
    def follow(self, src, dst):
        req = urllib.request.Request(src, headers={"apiKey": "DUMMY", "Authorization": "token DUMMY", "Accept": "application/json"})
        new = check_deps._StripAuthOnCrossHostRedirect().redirect_request(req, io.BytesIO(), 302, "Found", {}, dst)
        return {k.lower() for k in list(new.headers) + list(new.unredirected_hdrs)}

    def test_cross_host_redirect_drops_credentials(self):
        headers = self.follow("https://services.nvd.nist.gov/rest/json/cves/2.0", "https://elsewhere.example/x")
        self.assertNotIn("apikey", headers)
        self.assertNotIn("authorization", headers)
        self.assertIn("accept", headers)

    def test_same_host_redirect_keeps_credentials(self):
        headers = self.follow("https://services.nvd.nist.gov/rest/json/cves/2.0", "https://services.nvd.nist.gov/other")
        self.assertIn("apikey", headers)
        self.assertIn("authorization", headers)


class UpstreamAcknowledged(unittest.TestCase):
    """upstream_acknowledged silences exactly the listed version (issue #45)."""

    COMPONENT = {
        "name": "zlib", "version": "1.3.2", "kind": "toolchain-port",
        "watch": {"rule": "github-release", "repo": "madler/zlib"},
        "security_critical": True,
        "upstream_acknowledged": {"1.4": "not takeable, not reachable"},
    }

    def run_updates(self, latest, component=None):
        with tempfile.TemporaryDirectory() as d:
            manifest = pathlib.Path(d, "deps.json")
            manifest.write_text(json.dumps({"components": [component or self.COMPONENT]}), encoding="utf-8")
            stdout = io.StringIO()
            with mock.patch.object(check_deps, "MANIFEST", manifest), \
                 mock.patch.object(check_deps, "latest_upstream",
                                   lambda watch: {"kind": "version", "latest": latest, "source": "test"}), \
                 mock.patch.object(sys, "argv", ["check-deps.py", "--updates", "--json"]), \
                 contextlib.redirect_stdout(stdout):
                status = check_deps.main()
        return status, json.loads(stdout.getvalue())

    def test_acknowledged_version_is_not_a_finding(self):
        status, report = self.run_updates("1.4")
        self.assertEqual(status, 0)
        self.assertEqual(report["problems"], [])
        rec = report["components"][0]
        self.assertTrue(rec["behind"])
        self.assertTrue(rec["acknowledged"])

    def test_next_release_is_a_finding_again(self):
        status, report = self.run_updates("1.4.1")
        self.assertEqual(status, 1)
        self.assertEqual(report["problems"], ["zlib: 1.3.2 -> 1.4.1 available [security-critical]"])
        self.assertFalse(report["components"][0]["acknowledged"])

    def test_stale_entry_is_reported(self):
        caught_up = dict(self.COMPONENT, version="1.4")
        self.assertEqual(check_deps.stale_upstream_acks(caught_up), ["1.4"])
        self.assertEqual(check_deps.stale_upstream_acks(self.COMPONENT), [])


class PortFileWithoutTag(unittest.TestCase):
    """emscripten tags lag the emsdk release; fall back to emscripten-releases DEPS."""

    REVISION = "6503d1c639b451875dddf2391902505bc7a1f3ce"

    def fake_fetch(self, tagged):

        seen = []

        def fetch(url, data=None, headers=None, timeout=None):
            seen.append(url)
            if "/emscripten/7.0." in url and not tagged:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO())
            if url.endswith("/tools/ports/zlib.py"):
                return "VERSION = '1.4'\n"
            if url.endswith("emscripten-releases-tags.json"):
                return json.dumps({"releases": {"7.0.3": "2762556ab2453559dda8ae47fd0649e65afcf424"}})
            if "/DEPS?format=TEXT" in url:
                return base64.b64encode(f"vars = {{\n  'emscripten_revision': '{self.REVISION}',\n}}".encode()).decode()
            raise AssertionError(url)
        return fetch, seen

    def test_tag_is_used_when_present(self):
        fetch, seen = self.fake_fetch(tagged=True)
        with mock.patch.object(check_deps, "fetch", fetch):
            url, txt = check_deps.fetch_port_file("7.0.3", "zlib")
        self.assertIn("/emscripten/7.0.3/", url)
        self.assertEqual(len(seen), 1)

    def test_missing_tag_resolves_through_deps(self):
        fetch, seen = self.fake_fetch(tagged=False)
        with mock.patch.object(check_deps, "fetch", fetch):
            url, txt = check_deps.fetch_port_file("7.0.3", "zlib")
        self.assertIn(f"/emscripten/{self.REVISION}/tools/ports/zlib.py", url)
        self.assertIn("1.4", txt)

    def test_unknown_release_is_an_error_not_a_crash(self):
        fetch, _ = self.fake_fetch(tagged=False)
        with mock.patch.object(check_deps, "fetch", fetch):
            with self.assertRaises(ValueError):
                check_deps.fetch_port_file("7.0.9", "zlib")


class NvdConfiguration(unittest.TestCase):
    """NVD's virtualMatchString over-matches exact-version criteria (#61)."""

    CPE = "cpe:2.3:a:freetype:freetype"

    @staticmethod
    def cve(*matches):
        return {"id": "CVE-X", "configurations": [{"nodes": [{"cpeMatch": list(matches)}]}]}

    @staticmethod
    def m(version="*", vulnerable=True, product="freetype:freetype", **ranges):
        return {"vulnerable": vulnerable,
                "criteria": f"cpe:2.3:a:{product}:{version}:*:*:*:*:*:*:*", **ranges}

    def applies(self, cve, version="2.15.0"):
        return check_deps.nvd_cve_applies(cve, self.CPE, version)

    def test_exact_versions_elsewhere_do_not_apply(self):
        # CVE-2006-1861 as NVD returned it for 2.15.0 on 2026-12-15.
        cve = self.cve(*(self.m(v) for v in ("2.0.9", "2.1.3", "2.1.5", "2.1.10")))
        self.assertFalse(self.applies(cve))

    def test_exact_version_hit_applies(self):
        self.assertTrue(self.applies(self.cve(self.m("2.14.1"), self.m("2.15.0"))))
        self.assertTrue(check_deps.nvd_cve_applies(
            self.cve(self.m("1.4.0", product="zlib:zlib")), "cpe:2.3:a:zlib:zlib", "1.4"))

    def test_ranges(self):
        self.assertFalse(self.applies(self.cve(self.m(versionEndIncluding="2.4.10"))))
        self.assertFalse(self.applies(self.cve(self.m(versionEndExcluding="2.15.0"))))
        self.assertTrue(self.applies(self.cve(self.m(versionEndExcluding="2.15.1"))))
        self.assertTrue(self.applies(self.cve(self.m(versionStartIncluding="2.15.0",
                                                     versionEndIncluding="2.15.0"))))
        self.assertFalse(self.applies(self.cve(self.m(versionStartExcluding="2.15.0"))))
        self.assertTrue(self.applies(self.cve(self.m())))  # open wildcard

    def test_range_mixed_with_exact_entries(self):
        # CVE-2012-5668: <= 2.4.10 plus a list of exact versions.
        cve = self.cve(self.m(versionEndIncluding="2.4.10"), self.m("2.1.5"), self.m("2.2"))
        self.assertFalse(self.applies(cve))

    def test_not_vulnerable_and_other_products_ignored(self):
        cve = self.cve(self.m("2.15.0", vulnerable=False), self.m("2.15.0", product="oracle:jdk"),
                       self.m("2.8.1"))
        self.assertFalse(self.applies(cve))

    def test_no_configuration_for_product_is_kept(self):
        self.assertTrue(self.applies({"id": "CVE-X"}))
        self.assertTrue(self.applies(self.cve(self.m("1.0", product="oracle:jdk"))))

    def test_query_splits_ids(self):
        body = {"vulnerabilities": [
            {"cve": dict(self.cve(self.m("2.1.5")), id="CVE-OLD")},
            {"cve": dict(self.cve(self.m(versionEndExcluding="2.15.1")), id="CVE-NEW")},
        ]}
        with mock.patch.object(check_deps, "fetch_json", return_value=body):
            ids, err, dropped = check_deps.nvd_query(self.CPE, "2.15.0")
        self.assertEqual((ids, err, dropped), (["CVE-NEW"], None, ["CVE-OLD"]))


if __name__ == "__main__":
    unittest.main()
