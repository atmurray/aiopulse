# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.0] - 2026-12-22

### Added
- Per-hub send policy configuration: `ack_timeout`, `ack_retries`, `ack_retry_backoff`, `keepalive_interval`, `health_response_timeout`, `health_interval`, `health_retry_min`, `health_retry_max` (module constants as defaults, settable at init and at runtime)
- `Roller.battery_voltage` exposes the measured pack voltage alongside the percent
- Health responses are matched to their request by the echoed sequence number; a late answer to a previous request no longer satisfies the next check

### Changed
- The health response window default is now 3 seconds (a dropped answer is recovered by the retry/backoff instead of stalling the single-flight check queue)
- All inbound message handlers parse TLV records (behavior preserving)
- Health requests and responses are built and parsed as TLV records (behavior preserving)
- Retries pause `ack_retry_backoff` between attempts instead of hammering immediately
- A health check whose ack times out now waits for its data response instead of failing outright (the response is the success signal)
- Battery percent is modelled on a 3-cell Li-ion open-circuit discharge curve (previously a linear 9.45-12.375 V mapping)
- The command sequence counter increments per message and wraps to 1 (never 0)

### Fixed
- Health checks are single-flight per hub: one query is in flight at a time so the hub's radio never has overlapping queries (colliding answers were dropping responses)
- Concurrent disconnects collapse into one (previously a stopping hub and the run loop could both log and close at once)
- Stopping a hub now cancels its rollers' health updaters (previously they leaked and kept polling as zombies after reconnect)
- Initial health checks now wait for the hub's connect-time update stream to finish instead of racing it (the hub drops requests sent mid-stream)
- Inbound message checksums are now validated (corrupt frames are rejected instead of parsed)
- Health response matching now follows the sequence wrap rule (counter wrap yields 1, never 0)
- Inbound frames split across TCP reads were discarded as protocol errors; frames are now reassembled and a closed connection is reported instead of spinning
- Command sequence counter now wraps at 16 bits instead of overflowing after 32767 commands

## [0.6.0] - 2026-12-19

### Changed
- `Roller.get_health()` returns a `HealthStatus` result (`OK`, `NO_RESPONSE`, `FAILED`) instead of `None`
- `send_command()` raises `TimeoutError` if the hub handshake does not complete within 30 seconds, or if all acknowledgement retries are exhausted (ack timeouts previously returned silently)
- Deprecated `loop` parameter removal deferred to a future release (previously announced for 0.6.0)

### Removed
- `utils.unpack_roller_percent` (superseded by record-based position decoding)
- `Hub.send_healthcheck()` and `Hub.health_lock`, `Roller.health_lock` - replaced by a per-roller `asyncio.Event` response signal
- `HealthStatus.SKIPPED` - health checks queue behind in-flight commands instead of skipping

### Fixed
- Health checks were serialized one roller per minute by a skip gate that treated sibling health sends as user commands; they now run concurrently per roller (shared ack pipeline, parallel data responses)
- Health-check response window widened to 90 seconds: the hub answers `GET_HEALTH` serially over its per-blind RF link at up to tens of seconds per blind, so 30 seconds could not cover a multi-blind round
- `health_updater` task dying permanently on transient hub errors (issue #20)
- `command_lock` leaked when `protocol.send` raised, freezing all future commands
- Unbounded `handshake.wait()` in `send_command` could hang callers forever
- Unbounded TCP `create_connection` could stall the hub reconnect loop
- Health-check log messages now identify the roller (`host:name: ... roller id`)

## [0.5.0] - 2026-08-01

### Changed
- Minimum Python version is now 3.10
- Modernized asyncio patterns (removed loop parameter deprecation)
- Updated type hints to Python 3.10+ syntax
- Improved error handling with bounds checking
- Extracted CallbackMixin for shared callback logic
- Updated CI/CD with testing and type checking
- Organized protocol constants with enums

### Deprecated
- `loop` parameter in Hub.__init__() and Hub.discover() - will be removed in a future release

### Fixed
- Duplicate InvalidResponseException catch in hub.py
- Unsafe lock management in send_command()
- Missing bounds checking in response parsers

### Added
- CallbackMixin for shared callback logic
- HubEntity base class for hub entities
- Type annotations throughout codebase
- mypy type checking support
- GitHub Actions release workflow

## [0.4.7] - Previous release
