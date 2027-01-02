# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 0.2.1

### Fixed

- Request a fresh demo permit within the hosted demo's 2-minute TTL cap on
  `--new` and `--resume`, instead of asking for a 15-minute window the gateway
  rejects.
- Keep the same tool request key across resume while reminting an expired or
  over-cap permit.
- Enforce permit expiry and scopes before dispatching a tool call.
- Guard the permit-id write with compare-and-swap so a concurrent resume cannot
  clear or overwrite the claimed grant.

### Changed

- PyPI distribution name is now `amw-demo-echo`. The import package remains
  `amw_demo`, and the `amw-demo` / `amw-demo-echo` console scripts are unchanged.
  Environments that still have `amw-demo` installed should uninstall it before
  installing `amw-demo-echo`.
