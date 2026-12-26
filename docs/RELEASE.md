# RelayTV Release Notes and Compliance Checklist

This document records the release inputs and checks for official RelayTV
artifacts.

## Official Container Image

The public image is:

```text
ghcr.io/mcgeezy/relaytv:latest
```

The immutable release image is built by the Release Please workflow before a
GitHub Release is made public. Routine `main` branch CI builds publish the
`ghcr.io/mcgeezy/relaytv:main` tag for branch validation and do not overwrite
the release `latest` tag. The Dockerfile pins its base image by digest:

```text
python:3.13-slim@sha256:d168b8d9eb761f4d3fe305ebd04aeb7e7f2de0297cec5fb2f8f6403244621664
```

Base digest lookup used for this pin:

```bash
docker buildx imagetools inspect python:3.13-slim
```

## Build Arguments

Official image build arguments:

```text
RELAYTV_INSTALL_QT=1
RELAYTV_INSTALL_X11_OVERLAY=0
RELAYTV_INSTALL_HEADLESS=0
RELAYTV_INSTALL_NODE=0
RELAYTV_INSTALL_DENO=1
RELAYTV_INSTALL_IDLE_BROWSER=0
RELAYTV_INSTALL_OPS_TOOLS=0
RELAYTV_IMAGE_SOURCE=https://github.com/mcgeezy/relaytv
RELAYTV_IMAGE_REVISION=<git sha>
RELAYTV_IMAGE_VERSION=<git ref name or release tag>
```

Local builds may override optional runtime bundles with `docker compose build`
or `docker compose up -d --build`. Those local overrides are not the official
release image profile unless documented in a release.

## OCI Labels

Official images should expose these labels:

```text
org.opencontainers.image.title
org.opencontainers.image.description
org.opencontainers.image.source
org.opencontainers.image.revision
org.opencontainers.image.version
org.opencontainers.image.created
org.opencontainers.image.licenses
```

Inspect labels with:

```bash
docker inspect ghcr.io/mcgeezy/relaytv:latest
```

## Automated Release Flow

RelayTV uses Release Please on pushes to `main`.

Normal feature and fix changes should land through pull requests whose titles
use Conventional Commit format, for example:

```text
feat: add Jellyfin pairing status
fix(player): handle missing media duration
docs: clarify release install path
```

After releasable commits land on `main`, Release Please creates or updates a
release pull request. That pull request owns:

- the `CHANGELOG.md` update
- the `pyproject.toml` version bump
- the `.release-please-manifest.json` version update

This repository was bootstrapped from the `0.1.0` source baseline, so
the first Release Please run starts changelog collection at the configured
`bootstrap-sha` instead of importing the entire pre-automation history.

### Release Highlights

Most releases use only the generated changelog. When a release contains a
notable user-facing feature that warrants a short lead-in, add
`docs/release-highlights/<version>.md` in the feature pull request, using the
version without the leading `v`. Check the pending release PR for the target
version. If the file already exists, keep its sections and add a short heading
and a couple of sentences for each new highlight. Use one final `---` rule.

After the release image is published, the workflow places the highlight below
the hero image and above the generated notes. The file affects only the GitHub
Release body; Release Please continues to own `CHANGELOG.md`.

When the release pull request is merged, Release Please creates a draft GitHub
Release and source tag, for example `vX.Y.Z`. The release workflow then builds
and publishes immutable GHCR image tags:

```text
ghcr.io/mcgeezy/relaytv:vX.Y.Z
ghcr.io/mcgeezy/relaytv:X.Y.Z
ghcr.io/mcgeezy/relaytv:X.Y
ghcr.io/mcgeezy/relaytv:latest
```

Only after the image push succeeds does the workflow publish the draft GitHub
Release. If the image build or push fails, the release remains a draft so users
do not see a public GitHub Release before matching GHCR images are available.

The container image also exposes the release build metadata to the running app
through `RELAYTV_IMAGE_VERSION`, `RELAYTV_IMAGE_REVISION`,
`RELAYTV_IMAGE_CREATED`, and `RELAYTV_IMAGE_SOURCE`. The UI About menu reads
`/app/info` to show the current version, link to the changelog, and report
whether a newer GitHub Release is available. Set
`RELAYTV_UPDATE_CHECK_DISABLED=1` to disable the cached GitHub release lookup.

Do not manually edit `CHANGELOG.md` for normal changes and do not manually tag
normal releases. Use a `Release-As: X.Y.Z` commit footer only when intentionally
overriding Release Please's next version.

Repository administrators must allow GitHub Actions to create pull requests for
the Release Please workflow. The workflow uses the built-in `GITHUB_TOKEN` with
repository write permissions.

## Realtime Compatibility Gate

When a release changes realtime delivery, reverse-proxy handling, public state
payloads, or companion-client selection, retain the following smoke matrix in
addition to automated tests:

1. Confirm `/realtime/capabilities` advertises only implemented transports and
   a direct browser negotiates `relaytv.realtime.v1` on `/ui/ws`.
2. Confirm browser WebSocket delivery through a TLS-terminating proxy that
   forwards `Host`, `X-Forwarded-Proto`, Upgrade, and Connection headers.
3. Block WebSocket and confirm the browser, X11 overlay, Home Assistant, and
   Android clients select their SSE fallback; block both push transports and
   confirm supported clients retain `/status` polling.
4. Exercise a new server with an old browser cache and released companion
   clients, then exercise new companion clients against a server that returns
   `404` for `/realtime/capabilities`.
5. Verify token-unset, valid-token, missing-token, and rejected-token HTTP
   writes while read-only push remains compatible. Confirm credentials appear
   only in authorization headers, never WebSocket URLs or logs.
6. Restart the server with simultaneous browser, overlay, Home Assistant, and
   Android subscribers. Confirm reconnects refresh authoritative state without
   duplicate updates or stale state from retired connections.

Release the server capability before raising any companion minimum version.
The SSE compatibility routes remain supported until the architecture
compatibility boundary explicitly changes.

## License and Notice Files

The image includes RelayTV license and notice files under:

```text
/usr/share/doc/relaytv/LICENSE
/usr/share/doc/relaytv/COPYING
/usr/share/doc/relaytv/THIRD_PARTY_LICENSES.md
/usr/share/doc/relaytv/ASSETS.md
```

Generate the release-time third-party inventory with:

```bash
./scripts/generate-third-party-licenses.sh
```

## Runtime Mutation Policy

Official release images disable `yt-dlp` auto-update by default:

```text
RELAYTV_YTDLP_AUTO_UPDATE=0
```

Users may opt in to runtime updates, but audited/reproducible build claims only
cover the image as built and published. Runtime auto-update changes playback
resolver behavior after the image is built and is not part of the audited
release state.

Opting in tracks yt-dlp's **nightly** channel by default
(`RELAYTV_YTDLP_UPDATE_CHANNEL=nightly`), so the running resolver may be a
pre-release build rather than a published version. That is deliberate — site
changes break extractors faster than the stable channel releases, and stable
went six weeks between releases while YouTube playback was broken — but it puts
the resolver further from the audited image than a released version would.
`RELAYTV_YTDLP_UPDATE_CHANNEL=stable` limits updates to released versions.

Updated copies install to `RELAYTV_YTDLP_UPDATE_DIR` (`/data/ytdlp`) on the data
volume and therefore persist across container recreates, so the resolver in use
is not reset by redeploying the image. Removing that directory returns the
device to the version the image shipped.

## Source Mapping

For immutable releases, prefer this process:

1. Tag the source revision, for example `vX.Y.Z`.
2. Build/publish the image from that tag or record the exact `main` revision.
3. Attach a source tarball and generated third-party inventory to the GitHub
   Release.
4. Ensure the image label `org.opencontainers.image.revision` matches the source
   revision used for the build.

`latest` is convenient for normal installs, while immutable tags are preferred
for audited deployments. Published-image installs can pin or roll back to an
immutable release tag (or return to `latest` via `--branch main`) with the same
bootstrap script:

```bash
~/relaytv/install.sh --branch vX.Y.Z
```
