# Dependencies

What this engine builds against, where each version is written down, and how a
security fix reaches it. The machine-readable version is
[`tools/deps.json`](../tools/deps.json); `tools/check-deps.py --verify` fails
the build when the two disagree, so this page cannot quietly rot.

## The inventory

Native, and therefore part of the shipped wasm:

| | In use | Where the version lives | How it moves |
|---|---|---|---|
| MuseScore | 4.7.8 | `musescore` submodule | watched daily; mechanical bump automated, corpus gate + shadow copies by hand |
| FreeType | 2.15.0 | `thirdparty/freetype/` | vendored, ours to bump |
| HarfBuzz | 12.3.0 | `SetupHarfBuzz.cmake` (submodule) | MuseScore's muse_deps channel |
| brotli | 1.2.1 | `thirdparty/brotli/` | vendored, ours to bump |
| zlib | 1.4 | emscripten port, follows the emsdk pin | only via an emsdk bump |
| msdfgen | 1.4 (MuseScore fork) | `thirdparty/msdfgen/` | frozen on purpose |

Toolchain and CI:

| | In use | Where |
|---|---|---|
| emsdk / Emscripten | 7.0.5 | `build.yml`, `tools/build-wasm-docker.sh` — tag and image digest |
| Ubuntu | 24.04 | `build.yml`, `Dockerfile` |
| g++ | 10 | `Dockerfile` |
| Node | 26 (supported to 2029-04-30) | `build.yml`; package declares `engines: >=18` |

Build-time npm packages (`web-public`, none of them shipped — the wrapper is
published as bundles) and the workflow's actions are covered by Dependabot:
rollup, typescript, and actions on their current majors.

Those two are the only entries in `deps.json` without a version. They say
`"@tree"` instead, and `web-public/package-lock.json` answers for them. The
reason is that Dependabot rewrites the lockfile and is not allowed to rewrite
the manifest: a number here would be a second source of truth that goes stale
on the exact commit that updates the dependency, and `--verify` would then
fail every dependency update for disagreeing with the update. It did, once —
rollup 4.63.1, pull request #4, red for no other reason. A Dependabot pull
request now needs no companion edit; merge it when CI is green.

## Why release currency is the primary signal

The obvious design is to point a CVE scanner at the dependency list. That does
not work for vendored C libraries, and the FreeType bump of 2026-08-30 is the
worked example.

FreeType 2.14.1 was affected by nine CVEs fixed in 2.14.2 and 2.14.3. Asked
about exactly that version:

* **OSV**, queried as `pkg:generic/freetype@2.14.1`, returned **zero**
  vulnerabilities. Zero for zlib and brotli too; only HarfBuzz produced hits,
  and those were OSS-Fuzz entries.
* **NVD**, queried by `cpe:2.3:a:freetype:freetype:2.14.1`, returned **one** of
  the nine (CVE-2026-23865). Three sampled from the remainder — CVE-2026-22007,
  -22018, -34268 — turn out to be filed against Oracle Java, which bundles
  FreeType, with no FreeType CPE attached.

The blind spots are not the same in both, which is why both run: NVD found
nothing for FreeType beyond that one entry but did report two zlib CVEs that
OSV missed entirely (both inapplicable here — see the triage table below).
Neither is a substitute for reading whether you are on the current release.

What did say it plainly was FreeType's own `docs/CHANGES`: *"A bunch of
potential security problems have been found. All users should update."* And
the distributions, which map the Oracle-filed CVEs back onto FreeType
([GLSA 202608-02](https://security.gentoo.org/glsa/202608-02)).

NVD can also err the other way. Since it reprocessed its configurations in
June 2026, its `virtualMatchString` query matches any CVE whose configuration
names an exact version of the product, whatever version was asked about. The
report of 2026-12-15 (#61) therefore listed 36 FreeType CVEs from 2006–2014
and CVE-2025-23022 (configured for 2.8.1) against 2.15.0, zlib CVEs for 1.1.4
and 1.2.x against 1.4, and so on. Ranges are still evaluated correctly. The
script now checks each returned CVE against its own `cpeMatch` entries —
exact version, `versionStart*`/`versionEnd*` — and counts but does not report
the ones that exclude the version in use. A CVE that carries no configuration
for the product is kept: that would be guessing.

So `tools/check-deps.py` treats **"are we on the current upstream release"** as
the signal that decides, and runs OSV and NVD as a second opinion whose silence
proves nothing. For a runtime or a runner image the question is different again
— there is always a newer Node — so those are watched by *end of support*
instead.

## Triaging what the feeds do report

A finding that is real but not applicable has to be written down, or it files
the same issue every Monday until nobody reads the issue any more. Each
component in `tools/deps.json` may carry an `advisories_acknowledged` map of
advisory ID to reason; those are still printed, but they no longer count as
findings. What is acknowledged today, and why:

| Advisory | | Why it does not apply |
|---|---|---|
| OSV-2023-137 | harfbuzz | Heap-buffer-overflow in `Coverage::get_population` — shaping code, so it *would* be reachable, but it was fixed in 2023 and 12.3.0 sits 4116 commits ahead of the fix and none behind. OSV records it as a commit range, which is why a version query still matches. |
| OSV-2026-53 | harfbuzz | Use-after-free in `graph::LigatureSubstFormat1::shrink` — hb-subset. The only HarfBuzz API this engine calls is the shaping one; nothing calls `hb_subset_*`. Linked in only because muse_deps builds the amalgamated source. |
| OSV-2026-962 | harfbuzz | Uninitialized value in `iup_delta_optimize` — hb-subset, same reasoning. |
An acknowledgement is a claim about *this* build and it expires with the next
bump of that dependency: re-check them when the version moves. Two zlib entries
stood here until the emsdk bump took zlib to 1.3.2 — CVE-2026-22184 (`contrib/untgz`,
not built) and CVE-2026-27171 (`crc32_combine64`, not called). NVD reports
nothing against 1.3.2, so both were removed rather than carried forward, which
is the rule working as intended.

`upstream_acknowledged` is the same idea for `--updates`: an upstream release
that was triaged and cannot or need not be taken yet, with the reason. It
silences exactly that version, and an entry the declared version has caught up
with fails `--verify` until it is removed. Today it holds none; its first entry,
zlib 1.4, went with the emsdk bump that took the port there (see the zlib
notes below).

## What runs when

* **Every build** (`build.yml`, native job): `check-deps.py --verify`. Offline,
  sub-second. Every version in the manifest must match what the tree actually
  builds — the directory name under `thirdparty/`, the pin in
  `SetupHarfBuzz.cmake`, the image tag in the workflow. The npm entries are the
  exception: they carry no version to compare, the lockfile supplies it, and
  the report marks them `tracked` rather than `ok`.
* **Weekly** (`dependencies.yml`, Mondays): `--verify --online --updates
  --advisories`. Asks each upstream for newer releases, resolves zlib against
  the pinned emsdk's port file, queries OSV and NVD, and files one running
  GitHub issue when something has moved. A broken checker goes red instead, so
  the two failure modes stay distinguishable.
* **Daily** (`musescore-release.yml`, 05:23 UTC): `--updates --only musescore
  --json`, a single API call. MuseScore alone, because it is the one dependency
  the weekly cadence kept missing: 4.7.5 appeared on a Tuesday, the Monday run
  had been the day before, and the finding would then have arrived as a comment
  on an issue that was already open. It gets its own label, its own issue, and a
  draft pull request carrying the mechanical half of the bump.
* **Continuously**: Dependabot, for npm and the actions.

Set an `NVD_API_KEY` repository secret to lift the NVD rate limit; without it
the script paces itself and the job takes a minute or two longer.

## Updating each one

**FreeType, brotli** — vendored, so they move on our schedule. Recipe and
signature check in the README next to each. FreeType changes glyph outlines and
metrics, so a bump goes through the corpus gate; 2.14.1 → 2.14.3 was measured
over all 569 vtest scores and the fingerprints came out byte-identical (the
release's rendering changes are in LCD filtering, which this build does not
use). 2.14.3 → 2.15.0, taken together with brotli 1.2.0 → 1.2.1 on
2026-10-29, left all 570 fingerprints bit-identical too, SVG included.

**HarfBuzz** — comes from `musescore/muse_deps@legacy`, which currently offers
only 12.3.0 and 7.1.0, so 12.3.0 *is* current for the channel. Going past it
means leaving the channel (`prefetch/` already pre-seeds the archive, so it is
a URL and a 7z) and re-measuring the corpus baseline, because HarfBuzz decides
glyph advances and with them the layout the baseline was recorded against.
12.3.1 and 12.3.2 are fuzzing and NULL-dereference hardening, no CVE.

Being stuck on 12.3.0 has a second cost, which the emsdk bump exposed: it does
not compile under Clang 21. `hb.hh` promotes a list of warnings to errors with
`#pragma GCC diagnostic`, one of them `-Wunused`, and Clang 21 moved
`-Wunused-template` into that group — nineteen errors out of HarfBuzz's own
headers. Newer HarfBuzz fixes it. Since the version is not ours to pick, the
top-level `CMakeLists.txt` sets `HB_NO_PRAGMA_GCC_DIAGNOSTIC_ERROR` for that
target, which is HarfBuzz's own opt-out for the block. A command-line `-Wno-`
would not work: the pragma outranks it. Nothing about the generated code
changes, and the native corpus fingerprint is unchanged by it.

**zlib** — not directly updatable. The wasm links whatever the pinned emsdk's
port ships, today 1.4; the native CLI links the distro package and gets distro
security updates. The only route to a newer zlib is an emsdk bump.

zlib 1.4 arrived with emsdk 7.0.3 on 2026-12-06: emscripten 7.0.1 moved the
port from 1.3.2 to 1.4 (#28210). `--verify --online` resolves the port file
through the emscripten tag, and when emscripten has not pushed that tag yet —
the case for 7.0.3, whose emsdk release and Docker image were a day old with
no emscripten tag in sight — through `emscripten-releases-tags.json` and the `DEPS` of that
emscripten-releases revision, the way emsdk itself finds it.

Until then zlib 1.4 (2026-11-04) was acknowledged in `deps.json` under
`upstream_acknowledged` rather than taken, for two reasons (#45). It was not
takeable: emsdk 7.0.0 still names 1.3.2 with the same hash in
`tools/ports/zlib.py`, so not even the next emsdk major moved it. And it was not
reachable: the engine calls `inflateInit2`/`inflate`/`inflateEnd` and
`deflateInit2`/`deflate`/`deflateEnd` and nothing else
(`src/api/scoreguard.cpp`, MuseScore's `zipcontainer.cpp`), while every 1.4
security fix sits elsewhere — `inflateGetDictionary`, `inflateSync`,
`inflatePrime`, `inflateBack`, `deflatePrime`, `deflateResetKeep`, the `gz*`
layer (CVE-2026-85091 in `gzwrite`), minizip and `contrib/infback9`. minizip is
not linked. The entry silenced 1.4 only, and was removed with the bump that
reached it, as `--verify` demands.

**emsdk** — 7.0.5 since 2026-12-20 (#61). Two patch releases, and nothing
in them reaches this build: 7.0.4 only re-issued 7.0.2/7.0.3, which printed
an erroneous Binaryen version warning (and itself reports 7.0.2 in
`version.h`, hence straight to 7.0.5); 7.0.5 makes `emrun` listen on
`127.0.0.1` by default. The zlib port is 1.4 with the same hash as under
7.0.3.

7.0.3 came on 2026-12-06 (#45, #58). Three patch releases in one
step, and one item reached this build: the zlib port went to 1.4 in 7.0.1 (CI
log: `retrieving port: zlib from .../v1.4.tar.gz`). The rest — Embind invokers
generated at link time, the JS tools bundled with rolldown, `cDefs` as JS
symbols, JSPI browser minimums, SCons removed, WebGL extensions, `-jsD`
booleans, mimalloc 3.7.1 — is nothing this build uses. The wasm gate fired the
same eleven waivers on the same eleven scores with byte counts identical to
the v4.7.8-engine.1 release run on 7.0.0.

7.0.0 came on 2026-11-14. A major, and two items in its
changelog reach this build. libc++, libc++abi and compiler-rt moved to LLVM
23.1.3, whose libc++ drops many transitive header includes; MuseScore 4.7.7
relies on them (the first error was `kors_logger` using `std::shared_ptr`
without `<memory>`), so the top-level `CMakeLists.txt` defines
`_LIBCPP_KEEP_TRANSITIVE_INCLUDES_LLVM23` for the wasm build — libc++'s own
stopgap, to go once upstream adds the includes. And the default browser
minimums rose: Chrome 85 → 93, Firefox 79 → 92, Safari 15.0 → 15.4. The rest
(`EMCC_ONLY_FORCED_STDLIBS`, `libemcc` for `-nostdlib`, pipe capacity, WasmFS
OPFS, side modules) is nothing this build uses. The zlib port stayed 1.3.2
with the same hash. The wasm gate fired the same eleven waivers on the same
eleven scores with byte counts identical to the 4.7.7 release run on 6.0.13
— a new compiler and libc++, and the float noise did not move.

6.0.13 came on 2026-10-30. Four patch releases in one step, and
none of them reached this build: 6.0.11 and 6.0.13 removed `FS.findObject`
and `FS.filesystems` (and deprecated `FS.analyzePath`), which nothing here
calls; the rest is embind, SDL3, MEMORY64, wasm2js and launcher work. The
zlib port stayed 1.3.2 with the same hash. The wasm gate fired the same
eleven waivers on the same eleven scores, byte counts identical to the
6.0.9 run — the float noise did not move.

6.0.9 came on 2026-09-14, and is the reason zlib is current. That step was
a patch: emscripten 6.0.9 marks `WASM_BINDGEN` experimental and gives
`-sCROSS_ORIGIN_STORAGE` its streaming path back, and this build sets neither.
zlib did not move with it — the port file names 1.3.2 with the same hash under
both. The bump was therefore a pin change and a wasm gate run, and the gate
answered: the same eleven waivers fire on the same eleven scores, with byte
counts identical to the last 6.0.8 run down to the last SVG byte. The float
noise did not move.

The jump before it, 4.0.7 → 6.0.8 on 2026-08-30, was the one that cost
something — two majors, and worth keeping on the record since the note that
used to stand here guessed at it:

* Three link settings in `CMakeLists.txt` had gone: `USE_ES6_IMPORT_META`,
  and `NODEJS_CATCH_EXIT` / `NODEJS_CATCH_REJECTION`, removed in 5.0.3. All
  three survive as legacy settings at exactly the values we were passing, so
  nothing broke — they were simply dropped.
* HarfBuzz 12.3.0 stopped compiling, which is the interesting one; see its
  entry above.
* The float noise did **not** move. The wasm gate fires exactly the same
  eleven waivers on the same eleven scores as under 4.0.7 — nothing new, none
  gone stale. The artifact grew from 9.28 to 9.48 MB of wasm, the JS glue
  shrank slightly, the resource pack is unchanged.

**MuseScore** — two halves, and only one of them is work. The mechanical half
is automated: `musescore-release.yml` notices a release within a day and opens a
draft pull request that moves the submodule gitlink and the version strings
(`tools/bump-musescore.py`). It may write six paths and no others;
`tools/check-bump-diff.sh` holds it to that against the index, so a violation
pushes no branch at all. What the bot must never touch is
`src/shadow/upstream.lock`, the shadow copies, `resources/` and the corpus
baseline — a draft that arrived looking finished would be worse than no draft.

The other half is why that pull request is a draft: re-derive every shadow copy,
re-check the forced prelude, re-copy the verbatim data files under `resources/`,
then re-run the corpus gate and judge each deviation on its own
(`src/shadow/README.md`). The draft carries that as a checklist, and the build
it dispatches names every drifted file, so the work starts from a list rather
than a search.

Note that `main` no longer has `src/framework` at all:
the `muse_framework` split has landed, and there freetype, harfbuzz and msdfgen
arrive through `require_dep()` from muse_deps rather than as vendored trees. The
next submodule bump past 4.7.x therefore changes where the font stack comes
from — which is one more reason FreeType now lives in this repository.

**rollup, typescript** — Dependabot's, end to end. Build-time only and not
shipped, so a bump is a green pull request and a merge; there is no manifest
edit to make alongside it, by design (see the inventory above). What is worth
checking before merging is that the pull request is still the current version
— an update that sits open long enough gets overtaken, and Dependabot does not
reliably raise the target of a pull request that is already open.

**msdfgen** — deliberately frozen. It is a MuseScore rework of 1.4, not stock:
`ifontface.h` compares glyph shapes over its by-value `EdgeSegment` types, which
do not exist upstream in 1.4 or in today's 1.13. It is build-only — nothing in
the conversion path calls `FontsEngine::render()`, so dead-code elimination
strips it from the wasm entirely. It only has to compile.

## Upstream is not a security channel for this

Worth stating once, because it is the assumption the old arrangement rested on:
waiting for MuseScore does not deliver these fixes. When FreeType was moved into
this repository, `muse_deps/prebuilt.lock` — rebuilt 2026-08-17, five months
after FreeType 2.14.3 — still pinned freetype 2.14.1, harfbuzz 12.3.0 and zlib
1.3.1. Upstream was exactly as far behind as we were.
