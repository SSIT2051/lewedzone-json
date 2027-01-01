# Lewdzone — Hydra Launcher download source

A reproducible builder for a [Hydra Launcher](https://hydralauncher.gg/) download
source that indexes the games published on [lewdzone.com](https://lewdzone.com/).

The generated `lewdzone.json` follows the community source format documented by
the Hydra Library and can be submitted at
<https://library.hydra.wiki/submit/>. The format is the same one used by the
sources described in the official
[download sources guide](https://docs.galinhaman.com/en/download-sources.html):
a top-level object with `name` and `downloads`, where every download has
`title`, `fileSize`, `uploadDate`, `uris` and `repackLinkSource`.

## What the source contains

The current build indexes all 25 game sitemaps (24,345 game pages) and keeps
only games that expose at least one link on a hoster Hydra can actually
download from:

| Item | Value |
| --- | --- |
| Entries | 18,906 |
| Download links | 24,149 |
| Pixeldrain | 12,308 |
| Gofile | 9,014 |
| Datanodes | 1,174 |
| Vikingfile | 898 |
| Mediafire | 755 |
| Non-Windows entries | 494 (tagged `(Android)`, `(Mac)`, `(Linux)` or `(iOS)`) |
| Entries without a reported size | 26 (kept as `N/A`) |

Pixeldrain and Gofile come first because Hydra resolves them locally and they
are the most reliable. Datanodes, Vikingfile and Mediafire are kept only for
games that have no Pixeldrain or Gofile link. Hosters that Hydra Library does
not allow are omitted, because one bad URI makes the whole submission fail.

Each entry is one game version. Windows is preferred; if a game has no Windows
link, the first available platform is used and the platform is appended to the
title so it is not mistaken for the Windows build. `--all-platforms` emits one
entry per platform instead.

## Requirements

- Python 3.10+ (standard library only, no third-party packages)
- Network access to `lewdzone.com`

## Build

```bash
python3 scripts/build_source.py
```

This scans every game sitemap and writes `lewdzone.json` in the current
directory. It caches resolved tokens in `cache/lewdzone_tokens.json`, so later
runs skip the slow reveal step.

A full build takes a couple of hours: every download button must be revealed
through the site's interstitial API, which is the slow, rate-limited part. The
token cache makes interrupted runs resumable.

For a quick sample, limit the scan to the first sitemap:

```bash
python3 scripts/build_source.py --sitemaps 1 --workers 10
```

### Options

| Option | Meaning |
| --- | --- |
| `--sitemaps N` | Use the first `N` game sitemaps. Default: all. |
| `--limit N` | Stop after `N` game pages (useful for testing). |
| `--workers N` | Concurrent page fetches. Default: 8. |
| `--resolve-batch N` | Tokens revealed per batch. Default: 30. |
| `--all-platforms` | Emit one entry per platform instead of one per game. |
| `--keep-all-hosters` | Keep Datanodes/Vikingfile/Mediafire even when Pixeldrain or Gofile exists. |
| `--verify-links` | Check Pixeldrain/Vikingfile/Mediafire links and drop missing files. |
| `--link-cache PATH` | Link check cache. Default: `cache/link_status.json`. |
| `--incremental` | Fetch only game pages whose sitemap `lastmod` changed. |
| `--state PATH` | Incremental lastmod state. Default: `cache/lastmods.json`. |
| `--max-changed N` | Cap incremental page fetches per run. Default: `0` (no cap). |
| `--page-delay SECONDS` | Wait before each page fetch. Default: `0`. |
| `--prune-cache` | Drop token and link cache entries no longer in the source. |
| `--dry-run` | Parse pages and print stats without resolving or writing. |
| `--allow-small` | Write the file even with fewer than 30 entries. |
| `--output PATH` | Output file. Default: `lewdzone.json`. |
| `--cache PATH` | Token cache. Default: `cache/lewdzone_tokens.json`. |
| `--check` | Validate an existing file instead of building. |

## Validate

```bash
python3 scripts/build_source.py --check --output lewdzone.json
```

The check enforces the submission rules that can be verified locally:

- top-level `name` and `downloads`
- at least 30 entries
- non-empty titles and `uris`
- every URI uses a hoster Hydra supports, with the URL shape its handler expects
- non-empty `fileSize`
- ISO-8601 `uploadDate`
- `repackLinkSource` points back to a Lewdzone game page
- no duplicate entries or duplicate URIs inside an entry

## Tests

The maintenance regression tests use only the standard library and do not
contact the network:

```bash
python3 -m unittest discover -s tests -v
```

They cover allowed and rejected hosters, token-cache persistence, failed
incremental rebuilds, and partial full runs. The GitHub Actions workflow runs
them before building the source.

## Submit to the Hydra Library

1. Put `lewdzone.json` on a public URL that returns HTTP 200 without a login.
   A public GitHub repository served through GitHub Pages or a raw URL works.
   Do not use a private repository: the library cannot authenticate.

   For a GitHub repository at `github.com/<you>/<repo>` with the file on
   `main`, the raw URL is:

   ```text
   https://raw.githubusercontent.com/<you>/<repo>/main/lewdzone.json
   ```

2. Open <https://library.hydra.wiki/submit/>.
3. Fill the form:
   - **Name**: `Lewdzone` (8/24 characters)
   - **Description**: `Adult games from Lewdzone with direct links on Hydra-supported hosters.` (71/100 characters)
   - **URL**: the public URL of `lewdzone.json`
   - **This source contains classics games**: leave unchecked (this source has no
     ROMs or emulated classics).
4. Tick the confirmation checkbox and submit.

The library reviews every submission. A new source normally starts with a
lower trust status; that is expected.

## How it works

1. `sitemap.xml` lists `lz_games-sitemap.xml` … `lz_games-sitemap25.xml`. The
   script reads the selected sitemaps and collects every `/game/<slug>/` URL.
2. Each game page is parsed for the `<h1>` title, `Current Game Version`,
   `Game Size`, `Release Date`, and the platform sections. Current pages use
   anchors shaped like `/go/#t=<token>` with an `lz-dl` class; the older
   `downloadLink d-<hoster>` markup is still accepted. The token payload also
   names the hoster and platform, which is used to group links per platform.
3. Each token is exchanged through the site's own interstitial API
   (`/go/api.php`, `action=start` → wait → `action=reveal`). The returned URL is
   the real hoster link. Tokens are cached so a rebuild does not repeat this.
4. Links are normalised to the exact shape Hydra's handlers accept, for example
   `https://gofile.io/?c=<id>` becomes `https://gofile.io/d/<id>`.
5. Only hosters with a Hydra downloader are kept. Split archives, update-only
   files, soundtracks, mods, patches and similar extras are skipped, because a
   single partial file is not a usable download option.
6. Pixeldrain and Gofile are preferred. Datanodes, Vikingfile and Mediafire are
   used only when a game has no Pixeldrain or Gofile link. With
   `--verify-links`, Pixeldrain, Vikingfile and Mediafire pages are checked and
   files the hoster reports as missing are dropped. Unknown responses and
   Cloudflare `403`s are kept, so a temporary block does not remove a good link.

Allowed hosters: Pixeldrain, Gofile, Mediafire, Vikingfile, Datanodes,
Buzzheavier, FuckingFast and Rootz. Hydra Library rejects Fileknot, Transfaze,
1fichier, FileKeeper and Archive.org with `INVALID_URI_HOSTER`, so those links
are skipped even when the launcher itself can open them. In practice Lewdzone
currently uses the first five. Pixeldrain and Gofile are the most reliable;
Mediafire, Vikingfile and Datanodes sit behind bot protection or a server-side
unlock and fail more often.

Lewdzone's current game pages mostly expose Fileknot and Transfaze. Both are
rejected by Hydra Library, so a rebuild keeps the allowed links collected
earlier and adds a new entry only when a page also offers an allowed hoster.

## Updating

### Automatically with GitHub Actions

The repository ships `.github/workflows/update-source.yml`. It has two schedules:

- **Every day at 12:00 UTC — incremental update.** It reads the sitemap
  `lastmod` values, fetches only the game pages that changed, and keeps the
  rest of `lewdzone.json` as it is. The run is capped at 150 pages, uses 3
  workers, and waits 0.4 seconds before each page fetch, so a normal day does
  not turn into a request burst. If the site changes more than 150 pages in a
  day, the rest wait for the next daily run or the weekly full run.
- **Every Sunday at 04:17 UTC — full rebuild and maintenance.** It fetches every
  game page, reveals every link, checks every checkable link, drops dead files,
  refreshes the `lastmod` state, and prunes token and link cache entries that no
  longer belong to the source.

Setup:

1. Push the repository to GitHub as a **public** repository (the JSON must be
   publicly readable).
2. Open **Settings → Actions → General → Workflow permissions** and choose
   **Read and write permissions**. The workflow already declares
   `contents: write`, but the repository setting must allow it.
3. Open the **Actions** tab, select **Update Lewdzone source**, choose **full**
   mode, and run it once. This first run has no token cache, so it reveals every
   link and can take a couple of hours. It also seeds the `lastmod` state used
   by the daily runs.
4. After that, leave the schedule alone. The daily run only touches changed
   pages, and the weekly run rebuilds everything.

The workflow uses `actions/cache` for `cache/lewdzone_tokens.json`,
`cache/link_status.json` and `cache/lastmods.json`, so the caches survive
between runs without being committed. Link results are reused for 7 days. You
can also trigger it manually and choose **incremental** or **full**; in full
mode you can pass a smaller `sitemaps` value for a quick test.

If the daily run starts without a `lastmod` state, it saves the current sitemap
as a baseline and makes no changes. The next daily run picks up changes from
that baseline. The weekly full run also refreshes the baseline.

### Manually

Daily-style incremental update:

```bash
python3 scripts/build_source.py --incremental --max-changed 150 \
  --workers 3 --page-delay 0.4 --verify-links
```

Weekly-style full rebuild:

```bash
python3 scripts/build_source.py --verify-links --prune-cache
```

The full command scans every game sitemap. The token cache makes repeat runs
fast. If the site changes its HTML or interstitial API, the parse or reveal step
will log failures; update the selectors in `scripts/build_source.py`.

## Notes and limitations

- The source contains adult content and is intended for adults only.
- One entry per game by default. Use `--all-platforms` if you want separate
  Windows, Linux, macOS, Android and iOS entries.
- Titles use `Game [version]`, matching how other community sources expose
  versions.
- `fileSize` is the size reported on the game page. Platform-specific downloads
  can differ slightly. 26 entries keep `N/A` because the page reports no size;
  the library accepts `N/A`, and other published sources use it too.
- `uploadDate` uses the page's release date and falls back to the sitemap
  `lastmod` when the page has no date.
- Multi-part archives are deliberately skipped. Hydra's client has experimental
  `uriGroups` support, but published sources do not use it yet, so a submitted
  source should not rely on it.
- The library may reject or de-list a source for any reason, including content
  policy. Submitting means you confirm you have the right to publish the source
  and its contents.
- Some hoster links are already dead when Lewdzone publishes them. The build
  checks Pixeldrain, Vikingfile and Mediafire and drops files the hoster reports
  as missing. Datanodes and Gofile cannot be checked cheaply; Datanodes also
  blocks non-browser requests, so Hydra's server unlock may fail even when the
  file exists.
- Hydra's green dot means the hoster is supported, not that the file still
  exists. A hoster can delete a file at any time; the next build removes it if
  it is checkable.
- If Lewdzone returns `403` or `429` during a run, lower `--workers` (for
  example to `5`) and rerun. The token cache keeps the work already done.

## Legal

This project only reads public pages and the site's own link-reveal endpoint. It
does not host, mirror or re-upload any file. The generated JSON contains links
that Lewdzone itself publishes. Respect the site's terms, the rights of the
content owners, and the law where you live.
