# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.19] - 2026-11-29

### Added
- Release Control shows the running version from `/opt/stingray/current/VERSION`, exposed as `running_version` in `/api/deploy/status` and `version` in `/api/health`.
- Deploy actions are hidden when the running version already matches the latest GitHub release; `Check for updates` remains available.

### Changed
- The legacy deploy file result is labelled `Last web deploy` so it is no longer presented as the running release. Timer and CLI deploys do not write that web-status file.

### Fixed
- Bumped the cached `deploy.js` asset to `?v=4` so browsers load the new logic.

## [0.2.18] - 2026-11-29

### Fixed
- Dashboard widgets no longer request history before the viewer session token is
  acquired. Those tokenless requests returned 401 and were misreported as a
  15-minute expiry, which stopped acquire retries and made a fresh page rotate
  between "Another browser is viewing the dashboard" and "Session expired".
  History calls now wait for the session gate, busy/error states keep retrying
  acquire, and only a rejection of a real token expires the session.
- Bumped the cached `store.js` asset to `?v=4` so browsers pick up the fix.

## [0.2.17] - 2026-11-29

### Added
- Server-enforced single browser session: `POST /api/session` acquire / renew
  (status only) / release, one global token with a fixed non-renewable 15-minute
  lease, and `X-Stingray-Session` on datapoints endpoints. The session expires at
  15 minutes even if the page stays open. Health, dashboard HTML and static
  assets stay open. Closing or reloading the page releases the session
  immediately.
- `scripts/compact_parquet.py`, shipped in the arm64 release, merges tiny chunks
  into one verified file per day, fsyncs the result and moves originals into
  `/mnt/stingray/archive/compact-<timestamp>/`. Dry run by default; `--apply`
  writes. Never deletes data.

### Changed
- Datapoint reads prune Hive day partitions to the query window and cache validated
  filenames per day for 30 s, so one query no longer enumerates every historical
  chunk. This removes the ~26 s `mode=latest` stall that froze the browser while
  the TFT stayed fresh.
- Trend/history chart defaults to 1 hour instead of 24 hours to reduce load.

### Fixed
- Browser polling no longer queues unbounded hung datapoints requests: expired or
  busy sessions are reported in a dashboard notice instead of silently showing
  stale values.

## [0.2.16] - 2026-11-28

### Fixed
- Parquet chunks are fsynced before rename and the day directory is fsynced
  after rename, so an unclean shutdown cannot leave a 0-byte chunk.
- Read queries skip zero-byte or bad-magic Parquet files and return clean empty
  results when none are usable; one damaged chunk no longer breaks the history
  or latest APIs.
- Added regression tests for fsync, empty-chunk rejection, and damaged-file
  tolerance.

## [0.2.15] - 2026-11-28

### Fixed
- Replaced the process-local Parquet chunk counter with UUIDv4 filenames so a
  restart can no longer overwrite previously written history.

## [0.2.14] - 2026-11-28

### Fixed
- History charts break the line and fill at real data gaps instead of drawing
  across missing samples.

## [Unreleased]

### Added
- Initial repository skeleton (Phase 00 / STG-001).
- Project plan: `STINGRAY_IMPLEMENTATION_PLAN.md`.
