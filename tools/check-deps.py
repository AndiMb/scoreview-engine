#!/usr/bin/env python3
"""Dependency inventory check for scoreview-engine.

Two jobs, deliberately separate:

  --verify      Offline. Every version in tools/deps.json must match what the
                tree actually builds. Cheap enough for every CI build, and it
                is what keeps the manifest — and docs/dependencies.md with it —
                from quietly going stale. The exception is an entry whose
                version reads "@tree": there the tree is the source of truth
                and the manifest only records where to find it. See TRACKED.

  --updates     Online. Ask each upstream whether a newer release exists.
                This is the *primary* security signal for the vendored C
                libraries, which sounds wrong until you look at the feeds:
                FreeType 2.14.1 had nine CVEs fixed in 2.14.2/2.14.3, and
                OSV knew none of them for pkg:generic/freetype@2.14.1 while
                NVD matched exactly one against cpe:2.3:a:freetype:freetype
                (most are filed against Oracle Java, which bundles FreeType).
                "Are we on the current release" is the question that has a
                reliable answer for these.

  --advisories  Online. OSV and NVD anyway, as a second pair of eyes. Never
                the only signal. Findings already triaged are listed per
                component in deps.json under advisories_acknowledged, with the
                reason; they are printed but do not count, because a real but
                inapplicable finding that reappears every week trains everyone
                to stop reading the report.

                The same holds for --updates: upstream_acknowledged lists an
                upstream version that was triaged and cannot or need not be
                taken yet (zlib 1.4 while the emsdk port is still 1.3.2), with
                the reason. It silences exactly that version; the next release
                is a finding again. An entry the declared version has caught
                up with is stale and is itself a finding — --verify reports it
                offline, so it cannot outlive the bump that made it moot.

Two switches cut across both jobs. --only NAME restricts the run to named
components, and --json replaces the report with the same findings as data.
Both exist for tools/bump-musescore.py, which must not parse prose to learn
that MuseScore has moved; --json also wins over --markdown when both are given.

Exit codes: 0 clean, 1 findings a human should read, 2 the check itself broke.
The weekly workflow files an issue on 1 and goes red on 2. stdlib only, so it
runs on a bare runner.
"""

import argparse
import base64
import datetime
import glob
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "tools" / "deps.json"

# A version the manifest deliberately does not carry. Everything Dependabot
# maintains has its version written in a lockfile the bot rewrites — and the
# bot cannot rewrite deps.json, so a copy here is a second source of truth
# that goes stale the moment a bump lands. rollup 4.63.1 (pull request #4)
# was exactly that: a green dependency update held up by a manifest it was
# not allowed to touch. Such an entry says "@tree", and the verify rule that
# would otherwise have compared the two answers for it instead.
TRACKED = "@tree"

UA = "scoreview-engine-check-deps"
TIMEOUT = 30
# Nothing this script asks for is large: the biggest answer is a 100-entry tag
# list. An unbounded read() is one broken or hostile upstream away from filling
# the runner's memory, and there is no version string worth that.
MAX_RESPONSE = 8 * 1024 * 1024


# --------------------------------------------------------------------------
# helpers


# Headers that carry a credential: GitHub's token, and the NVD key, which NVD
# takes as an ordinary header named apiKey. urllib's own redirect handling
# knows neither (issue #39).
_CREDENTIAL_HEADERS = {"authorization", "apikey"}


class _StripAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """Drop credentials when a redirect leaves the host they were meant for.

    urllib carries every header it was given straight to the redirect target.
    Neither the GitHub API nor NVD redirects across hosts today, and "today"
    is the entire strength of that guarantee - a token or an API key is not
    something to hand to whoever answers next.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        same_host = urllib.parse.urlparse(req.full_url).netloc == urllib.parse.urlparse(newurl).netloc
        if not same_host:
            for store in (new.headers, new.unredirected_hdrs):
                for name in [k for k in store if k.lower() in _CREDENTIAL_HEADERS]:
                    del store[name]
        return new


_OPENER = urllib.request.build_opener(_StripAuthOnCrossHostRedirect())


def fetch(url, data=None, headers=None, timeout=TIMEOUT):
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = json.dumps(data).encode() if data is not None else None
    if body:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs)
    with _OPENER.open(req, timeout=timeout) as resp:
        # One byte over the limit is enough to know it was exceeded, and
        # cheaper than trusting a Content-Length nobody has to send.
        raw = resp.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE:
        raise ValueError(f"{url}: response larger than {MAX_RESPONSE} bytes")
    return raw.decode("utf-8", "replace")


def fetch_json(url, data=None, headers=None, timeout=TIMEOUT):
    return json.loads(fetch(url, data=data, headers=headers, timeout=timeout))


def gh_headers():
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    h = {"Accept": "application/vnd.github+json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def parse_version(v):
    """'2.14.3' -> (2, 14, 3). Non-numeric tails sort last but compare stably."""
    parts = re.split(r"[.\-_]", str(v))
    out = []
    for p in parts:
        if p.isdigit():
            out.append((0, int(p), ""))
        elif p:
            out.append((1, 0, p))
    return tuple(out)


def newer(candidate, current):
    return parse_version(candidate) > parse_version(current)


def stale_upstream_acks(c):
    """upstream_acknowledged entries the declared version has caught up with.

    Such an entry silences nothing any more, and left in place it would
    silence that version again after a downgrade. Same rule as a corpus
    waiver that stops firing: remove it.
    """
    return [v for v in c.get("upstream_acknowledged", {})
            if not newer(v, c["version"])]


def run(cmd, cwd=None):
    """subprocess.run, but a missing executable is an outcome, not a traceback.

    Minimal build images do not always carry git, and a dependency checker that
    dies on that is worse than one that says so.
    """
    try:
        return subprocess.run(
            cmd, cwd=cwd or ROOT, capture_output=True, text=True, check=False
        )
    except (FileNotFoundError, NotADirectoryError) as e:
        return subprocess.CompletedProcess(cmd, returncode=127, stdout="", stderr=str(e))


def in_absent_submodule(relpath):
    """True when relpath is missing only because its submodule is not checked out.

    The weekly job has no reason to pull 800 MB of MuseScore to read a version
    out of one .cmake file, and a plain `git clone` has not pulled it either.
    Distinguishing that from a genuinely missing file keeps both quiet.
    """
    first = pathlib.PurePosixPath(str(relpath).replace("\\", "/")).parts[0]
    sub = ROOT / first
    return sub.is_dir() and not (sub / ".git").exists() and not (ROOT / relpath).exists()


# --------------------------------------------------------------------------
# verify rules — what the tree actually says


def verify_component(c, online):
    """Return (status, found, detail). status in ok / mismatch / skip / error."""
    rule = c.get("verify", {})
    kind = rule.get("rule")
    declared = c["version"]

    if kind == "dirname":
        matches = sorted(glob.glob(str(ROOT / rule["glob"])))
        dirs = [pathlib.Path(m).name for m in matches if pathlib.Path(m).is_dir()]
        if len(dirs) != 1:
            return "error", None, f"expected exactly one dir for {rule['glob']}, found {dirs}"
        found = dirs[0][len(rule["prefix"]):]
        return ("ok" if found == declared else "mismatch"), found, matches[0]

    if kind == "regex":
        path = ROOT / rule["file"]
        if not path.exists():
            if in_absent_submodule(rule["file"]):
                return "skip", None, f"{rule['file']} not checked out"
            return "error", None, f"missing file {rule['file']}"
        m = re.search(rule["pattern"], path.read_text(encoding="utf-8", errors="replace"))
        if not m:
            return "error", None, f"pattern {rule['pattern']!r} not found in {rule['file']}"
        return ("ok" if m.group(1) == declared else "mismatch"), m.group(1), rule["file"]

    if kind == "regex-all":
        found = set()
        for f in rule["files"]:
            path = ROOT / f
            if not path.exists():
                return "error", None, f"missing file {f}"
            hits = re.findall(rule["pattern"], path.read_text(encoding="utf-8", errors="replace"))
            if not hits:
                return "error", None, f"pattern not found in {f}"
            found.update(hits)
        if len(found) != 1:
            return "mismatch", "/".join(sorted(found)), f"disagreeing pins across {rule['files']}"
        got = found.pop()
        return ("ok" if got == declared else "mismatch"), got, ", ".join(rule["files"])

    if kind == "submodule-pin":
        # Not `git describe`: actions/checkout clones the submodule shallow
        # (.gitmodules says so), which leaves it without tags, and describe
        # then answers with a commit hash. The version the build actually
        # compiles is the one written in the submodule's own version file, and
        # that is readable however the checkout was made.
        sub = ROOT / rule["path"]
        vfile = sub / rule["version_file"]
        if not vfile.exists():
            return "skip", None, f"{rule['path']} not checked out"
        txt = vfile.read_text(encoding="utf-8", errors="replace")
        parts = []
        for pattern in rule["patterns"]:
            m = re.search(pattern, txt)
            if not m:
                return "error", None, f"{pattern!r} not found in {rule['version_file']}"
            parts.append(m.group(1))
        found = rule.get("join", ".").join(parts)
        if found != declared:
            return "mismatch", found, rule["version_file"]

        # The version string alone would not notice the submodule being moved
        # to a different commit that happens to carry the same version, so the
        # pin is checked too where git can answer.
        want = rule.get("commit")
        if want:
            r = run(["git", "ls-tree", "HEAD", rule["path"]])
            if r.returncode == 0 and r.stdout.strip():
                got = r.stdout.split()[2]
                if got != want:
                    return "mismatch", f"{found} @ {got[:8]}", f"pin expected {want[:8]}"
                return "ok", f"{found} @ {got[:8]}", rule["version_file"]
        return "ok", found, rule["version_file"]

    if kind == "npm-lock":
        lock = json.loads((ROOT / rule["lock"]).read_text(encoding="utf-8"))
        entry = lock.get("packages", {}).get(f"node_modules/{rule['package']}")
        if not entry:
            return "error", None, f"{rule['package']} not in {rule['lock']}"
        return ("ok" if entry["version"] == declared else "mismatch"), entry["version"], rule["lock"]

    if kind == "emscripten-port":
        # zlib's version is whatever the pinned emsdk ships — resolvable only
        # against that emsdk tag, so it needs the network.
        if not online:
            return "skip", None, "needs --online (emsdk port file)"
        emsdk = next((x["version"] for x in COMPONENTS if x["name"] == rule["follows"]), None)
        if not emsdk:
            return "error", None, f"no component {rule['follows']}"
        try:
            url, txt = fetch_port_file(emsdk, rule["port"])
        except urllib.error.HTTPError as e:
            return "error", None, f"{e.url}: HTTP {e.code}"
        except ValueError as e:
            return "error", None, str(e)
        m = re.search(r"^VERSION\s*=\s*['\"]([^'\"]+)['\"]", txt, re.M)
        if not m:
            return "error", None, f"no VERSION in {url}"
        return ("ok" if m.group(1) == declared else "mismatch"), m.group(1), f"emsdk {emsdk} port"

    return "skip", None, f"no verify rule ({kind})"


def fetch_port_file(emsdk, port):
    """(url, text) of tools/ports/<port>.py as shipped in emsdk <emsdk>.

    The emscripten tag is the readable route, but emscripten pushes its tags
    lazily: emsdk 7.0.3 and its Docker image were out while the emscripten
    repository had no 7.0.3 tag yet. Without one, resolve the release the way
    emsdk itself does — emscripten-releases-tags.json names the
    emscripten-releases revision, whose DEPS pins the emscripten revision —
    which is exactly the tree the pinned image was built from.
    """
    def port_file(ref):
        url = f"https://raw.githubusercontent.com/emscripten-core/emscripten/{ref}/tools/ports/{port}.py"
        return url, fetch(url, headers={"Accept": "text/plain"})

    try:
        return port_file(emsdk)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    tags = fetch_json(
        "https://raw.githubusercontent.com/emscripten-core/emsdk/main/"
        "emscripten-releases-tags.json"
    )
    release = tags.get("releases", {}).get(emsdk)
    if not release:
        raise ValueError(f"emsdk {emsdk}: no emscripten tag and not in emscripten-releases-tags.json")
    deps = base64.b64decode(fetch(
        f"https://chromium.googlesource.com/emscripten-releases/+/{release}/DEPS?format=TEXT",
        headers={"Accept": "text/plain"},
    )).decode("utf-8", "replace")
    m = re.search(r"['\"]emscripten_revision['\"]\s*:\s*['\"]([0-9a-f]{40})['\"]", deps)
    if not m:
        raise ValueError(f"emsdk {emsdk}: no emscripten_revision in emscripten-releases DEPS @ {release[:8]}")
    return port_file(m.group(1))


def resolve_tracked(components, online):
    """Fill in the versions the manifest says "@tree" for.

    Runs before everything else, so that every later section — the upstream
    query, the advisory feeds, --json — sees a real version and none of them
    has to know this sentinel exists. The verify pass is the one place that
    does: it reports these as `tracked` rather than `ok`, because "matches
    the tree" is not a statement worth making about a number that was just
    read out of the tree.

    A rule that cannot answer leaves the sentinel in place. That is a finding,
    not a crash: the lockfile is gone or unreadable, which is worth a line in
    the report and nothing more dramatic.
    """
    for c in components:
        if c.get("version") != TRACKED:
            continue
        status, found, detail = verify_component(c, online)
        c["tracked"] = {"found": found, "detail": detail, "rule_status": status}
        if found is not None:
            c["version"] = found


# --------------------------------------------------------------------------
# watch rules — what upstream has


def latest_upstream(watch):
    """What upstream has, as one of three answers.

      {"kind": "version", "latest": ..., "source": ...}
      {"kind": "eol",     "eol": "YYYY-MM-DD", "days": int, "source": ...}
      {"kind": "none",    "reason": ...}

    The eol shape exists because "is there a newer one" is the wrong question
    for a runtime or a runner image: there is always a newer Node, and Node 22
    is supported into 2027. What deserves a weekly answer there is how much
    support is left.
    """
    rule = watch.get("rule")

    if rule == "github-release":
        j = fetch_json(
            f"https://api.github.com/repos/{watch['repo']}/releases/latest",
            headers=gh_headers(),
        )
        tag = j.get("tag_name")
        if not tag:
            return {"kind": "none", "reason": "no release"}
        strip = watch.get("strip", "")
        if strip and tag.startswith(strip):
            tag = tag[len(strip):]
        return {"kind": "version", "latest": tag, "source": watch["repo"]}

    if rule == "github-tag":
        j = fetch_json(
            f"https://api.github.com/repos/{watch['repo']}/tags?per_page=100",
            headers=gh_headers(),
        )
        pat = re.compile(watch["pattern"])
        versions = [".".join(m.groups()) for m in (pat.match(t["name"]) for t in j) if m]
        if not versions:
            return {"kind": "none", "reason": "no tag matched"}
        return {"kind": "version", "latest": max(versions, key=parse_version),
                "source": watch["repo"]}

    if rule == "muse-deps-dir":
        # What the channel offers, not what upstream has released. HarfBuzz
        # upstream is far ahead, but anything outside this directory means
        # leaving MuseScore's dependency channel and re-measuring the corpus
        # baseline it decides.
        j = fetch_json(
            f"https://api.github.com/repos/{watch['repo']}/contents/{watch['path']}"
            f"?ref={watch['ref']}",
            headers=gh_headers(),
        )
        versions = [e["name"] for e in j if e["type"] == "dir"]
        if not versions:
            return {"kind": "none", "reason": "channel empty"}
        return {"kind": "version", "latest": max(versions, key=parse_version),
                "source": f"{watch['repo']}@{watch['ref']}"}

    if rule == "emscripten-releases":
        j = fetch_json(
            "https://raw.githubusercontent.com/emscripten-core/emsdk/main/"
            "emscripten-releases-tags.json"
        )
        return {"kind": "version", "latest": j["aliases"]["latest"],
                "source": "emsdk releases"}

    if rule == "nodejs-lts":
        j = fetch_json(
            "https://raw.githubusercontent.com/nodejs/Release/main/schedule.json"
        )
        entry = j.get(f"v{watch['major']}")
        if not entry or "end" not in entry:
            return {"kind": "none", "reason": f"no schedule for v{watch['major']}"}
        return eol_answer(entry["end"], f"Node {watch['major']} ({entry.get('codename', '')})".strip())

    if rule == "eol-date":
        # A date a human read off a deprecation notice and wrote down. No feed
        # publishes GitHub runner-image retirement in machine-readable form.
        return eol_answer(watch["end"], watch.get("source", "recorded in deps.json"))

    return {"kind": "none", "reason": f"not watched ({rule})"}


def eol_answer(end, source):
    end_date = datetime.date.fromisoformat(end)
    days = (end_date - datetime.date.today()).days
    return {"kind": "eol", "eol": end, "days": days, "source": source}


# --------------------------------------------------------------------------
# advisories — second opinion only


def osv_query(purl, version):
    try:
        j = fetch_json(
            "https://api.osv.dev/v1/query", data={"package": {"purl": f"{purl}@{version}"}}
        )
    except Exception as e:  # noqa: BLE001 - advisory path must never break the run
        return None, str(e)
    return [v["id"] for v in j.get("vulns", [])], None


def _same_version(a, b):
    """Equal as versions: '1.4' == '1.4.0', unlike parse_version tuples."""
    def key(v):
        k = list(parse_version(v))
        while k and k[-1] == (0, 0, ""):
            k.pop()
        return tuple(k)
    return key(a) == key(b)


def nvd_cve_applies(cve, cpe, version):
    """Does one of the CVE's own vulnerable CPE matches cover <cpe>:<version>?

    NVD's virtualMatchString is supposed to answer exactly this, and stopped
    doing so: since NVD reprocessed its configurations in June 2026, a CVE
    whose configuration names *any* exact version of the product matches
    every version. The report of 2026-12-15 (#61) listed CVE-2006-1861,
    configured for FreeType 2.0.9 to 2.1.10, against 2.15.0; zlib 1.4 drew
    CVEs configured for 1.1.4 and 1.2.x. Ranges (versionEnd*) were still
    evaluated correctly, so the server answer is a superset, and this narrows
    it back down from the configuration NVD sends along with each CVE.

    A CVE with no configuration for this product at all is kept: the feed
    matched it for a reason we cannot see, and dropping it would be guessing.
    """
    product = cpe.split(":")[:5]
    seen_product = False
    for config in cve.get("configurations", []):
        for node in config.get("nodes", []):
            for m in node.get("cpeMatch", []):
                parts = m.get("criteria", "").split(":")
                if parts[:5] != product:
                    continue
                seen_product = True
                if not m.get("vulnerable", True):
                    continue
                pinned = parts[5] if len(parts) > 5 else "*"
                if pinned == "-":
                    continue
                if pinned != "*":
                    if _same_version(pinned, version):
                        return True
                    continue
                v = parse_version(version)
                lo = m.get("versionStartIncluding")
                if lo and v < parse_version(lo):
                    continue
                lo = m.get("versionStartExcluding")
                if lo and v <= parse_version(lo):
                    continue
                hi = m.get("versionEndIncluding")
                if hi and v > parse_version(hi):
                    continue
                hi = m.get("versionEndExcluding")
                if hi and v >= parse_version(hi):
                    continue
                return True
    return not seen_product


def nvd_query(cpe, version):
    """(ids, error, dropped): CVEs NVD matched that do apply, and those it
    matched that its own configuration rules out (see nvd_cve_applies)."""
    match = f"{cpe}:{version}:*:*:*:*:*:*:*"
    url = (
        "https://services.nvd.nist.gov/rest/json/cves/2.0?virtualMatchString="
        + urllib.parse.quote(match)
        + "&resultsPerPage=2000"
    )
    headers = {}
    if os.environ.get("NVD_API_KEY"):
        headers["apiKey"] = os.environ["NVD_API_KEY"]
    try:
        j = fetch_json(url, headers=headers, timeout=60)
    except Exception as e:  # noqa: BLE001
        return None, str(e), []
    ids, dropped = [], []
    for v in j.get("vulnerabilities", []):
        cve = v["cve"]
        (ids if nvd_cve_applies(cve, cpe, version) else dropped).append(cve["id"])
    return ids, None, dropped


# --------------------------------------------------------------------------


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--verify", action="store_true", help="check the manifest against the tree (offline)")
    ap.add_argument("--updates", action="store_true", help="ask upstreams for newer releases")
    ap.add_argument("--advisories", action="store_true", help="query OSV and NVD")
    ap.add_argument("--online", action="store_true", help="allow network during --verify")
    ap.add_argument("--markdown", action="store_true", help="emit a markdown report")
    ap.add_argument("--only", action="append", metavar="NAME",
                    help="restrict the run to this component (repeatable)")
    ap.add_argument("--json", action="store_true", dest="as_json",
                    help="emit the findings as JSON instead of a report")
    args = ap.parse_args()

    if not (args.verify or args.updates or args.advisories):
        args.verify = True

    global COMPONENTS
    COMPONENTS = json.loads(MANIFEST.read_text(encoding="utf-8"))["components"]

    if args.only:
        wanted = set(args.only)
        unknown = wanted - {c["name"] for c in COMPONENTS}
        if unknown:
            # Exit 2, not 1: a name that is not in the manifest means the
            # caller is wrong about the tree, which is a broken check rather
            # than a dependency that moved.
            print(f"no such component: {', '.join(sorted(unknown))}", file=sys.stderr)
            return 2
        COMPONENTS = [c for c in COMPONENTS if c["name"] in wanted]

    online = args.online or args.updates or args.advisories

    # Before records, before the report: an "@tree" entry has to have turned
    # into a version by the time anything reads one.
    resolve_tracked(COMPONENTS, online)

    problems = []
    lines = []
    # The same findings as the report, one record per component, for --json.
    # Filled alongside the prose so the two can never disagree.
    records = {c["name"]: {"name": c["name"], "current": c["version"]}
               for c in COMPONENTS}

    def out(s=""):
        lines.append(s)

    if args.verify:
        out("## Manifest vs. tree" if args.markdown else "== manifest vs. tree ==")
        if args.markdown:
            out()
            out("| dependency | declared | found | |")
            out("|---|---|---|---|")
        for c in COMPONENTS:
            tracked = c.get("tracked")
            if tracked:
                # Already read out of the tree by resolve_tracked. Asking the
                # rule a second time would only compare the answer with itself.
                found, detail = tracked["found"], tracked["detail"]
                status = "tracked" if found is not None else "error"
            else:
                status, found, detail = verify_component(c, online)
            records[c["name"]]["verify"] = {
                "status": status, "found": found, "detail": detail,
                "tracked": bool(tracked)}
            if status == "ok":
                mark = "ok"
            elif status == "skip":
                mark = "skip"
            elif status == "tracked":
                mark = "tracked"
            elif tracked:
                mark = status.upper()
                problems.append(
                    f"{c['name']}: version is read from the tree, and the tree "
                    f"does not say ({detail})")
            else:
                mark = status.upper()
                problems.append(f"{c['name']}: manifest says {c['version']}, tree says {found} ({detail})")
            # "declared" is the wrong word for a tracked entry, and the mark
            # in the last column is what says so.
            for v in stale_upstream_acks(c):
                problems.append(
                    f"{c['name']}: upstream_acknowledged lists {v}, but "
                    f"{c['version']} is in use — remove the stale entry")
            declared = "(tree)" if tracked else c["version"]
            if args.markdown:
                out(f"| `{c['name']}` | {declared} | {found or '-'} | {mark} |")
            else:
                out(f"  {mark:8} {c['name']:16} declared {declared:10} found {found or '-'}"
                    + (f"   [{detail}]" if status not in ("ok", "tracked") else ""))
        out()

    if args.updates:
        out("## Upstream" if args.markdown else "== upstream ==")
        if args.markdown:
            out()
            out("| dependency | in use | upstream | |")
            out("|---|---|---|---|")
        for c in COMPONENTS:
            try:
                ans = latest_upstream(c.get("watch", {}))
            except Exception as e:  # noqa: BLE001
                ans = {"kind": "none", "reason": f"query failed: {e}"}

            if ans["kind"] == "version":
                latest = ans["latest"]
                behind = newer(latest, c["version"])
                acked = behind and latest in c.get("upstream_acknowledged", {})
                mark = "BEHIND" if behind else "current"
                if acked:
                    mark = "BEHIND (acknowledged)"
                elif behind:
                    sec = " [security-critical]" if c.get("security_critical") else ""
                    problems.append(f"{c['name']}: {c['version']} -> {latest} available{sec}")
                right = latest
                records[c["name"]].update(
                    kind="version", latest=latest, behind=behind,
                    acknowledged=acked, source=ans.get("source"))

            elif ans["kind"] == "eol":
                days = ans["days"]
                # Six months is enough warning for a runner image or a Node
                # major and short enough that the warning still means something.
                if days < 0:
                    mark, right = "EOL", f"unsupported since {ans['eol']}"
                    problems.append(f"{c['name']}: unsupported since {ans['eol']} ({ans['source']})")
                elif days < 180:
                    mark, right = "EOL SOON", f"{ans['eol']} ({days} d)"
                    problems.append(f"{c['name']}: support ends {ans['eol']}, in {days} days ({ans['source']})")
                else:
                    mark, right = "current", f"{ans['eol']} ({days} d)"
                records[c["name"]].update(
                    kind="eol", eol=ans["eol"], days=days, behind=False,
                    source=ans.get("source"))

            else:
                mark, right = "-", ans["reason"]
                records[c["name"]].update(
                    kind="none", reason=ans["reason"], behind=False)

            if args.markdown:
                out(f"| `{c['name']}` | {c['version']} | {right} | {mark} |")
            else:
                out(f"  {mark:9} {c['name']:16} {c['version']:10} {right}")
        out()

    if args.advisories:
        out("## Advisory feeds (advisory only)" if args.markdown else "== advisory feeds ==")
        out()
        if args.markdown:
            out("Coverage for vendored C libraries is partial — treat a clean result as")
            out("no evidence, not evidence of absence. Release currency above is the")
            out("signal that actually holds.")
            out()
        for c in COMPONENTS:
            hits = []
            if c.get("purl"):
                ids, err = osv_query(c["purl"], c["version"])
                hits.append(("OSV", ids, err, []))
            if c.get("cpe"):
                ids, err, dropped = nvd_query(c["cpe"], c["version"])
                hits.append(("NVD", ids, err, dropped))
                time.sleep(7 if not os.environ.get("NVD_API_KEY") else 1)

            # Advisory IDs already triaged, with the reason recorded in
            # deps.json. Without this a permanent finding — an OSS-Fuzz entry
            # against a version we have accepted, say — files the same issue
            # every Monday until nobody reads it any more.
            known = set(c.get("advisories_acknowledged", {}))

            for feed, ids, err, dropped in hits:
                records[c["name"]].setdefault("advisories", []).append({
                    "feed": feed,
                    "ids": ids or [],
                    "fresh": [i for i in (ids or []) if i not in known],
                    "acknowledged": [i for i in (ids or []) if i in known],
                    "not_this_version": dropped,
                    "error": err,
                })
                if err:
                    detail = f"query failed ({err[:60]})"
                elif ids:
                    fresh = [i for i in ids if i not in known]
                    seen = [i for i in ids if i in known]
                    detail = ", ".join(ids)
                    if seen:
                        detail += f"  (acknowledged: {', '.join(seen)})"
                    if fresh:
                        problems.append(f"{c['name']}: {feed} reports {', '.join(fresh)}")
                else:
                    detail = "none"
                if dropped:
                    # Counted, not listed: the IDs are the noise this filter
                    # exists to keep out of the report.
                    detail += (f"  ({len(dropped)} more matched by NVD whose"
                               f" configuration excludes {c['version']})")
                if args.markdown:
                    out(f"* `{c['name']}` - {feed}: {detail}")
                else:
                    out(f"  {c['name']:16} {feed}: {detail}")
        out()

    if args.as_json:
        # No prose at all on this path: the caller is a script, and a
        # stray human-readable line ahead of the document would break
        # json.load on the other side.
        print(json.dumps({"components": list(records.values()),
                          "problems": problems}, indent=2))
        return 1 if problems else 0

    print("\n".join(lines))

    if problems:
        print("## Needs a look" if args.markdown else "== needs a look ==")
        print()
        for p in problems:
            print(f"* {p}" if args.markdown else f"  ! {p}")
        return 1

    print("all dependencies current and the manifest matches the tree.")
    return 0


if __name__ == "__main__":
    # 0 clean, 1 findings a human should read, 2 the check itself broke.
    # The weekly workflow files an issue on 1 and goes red on 2 — a drifted
    # dependency and a broken checker deserve different reactions.
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        import traceback

        traceback.print_exc()
        sys.exit(2)
