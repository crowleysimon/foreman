# Security Policy

## Supported versions

Security fixes are applied to the `main` branch.

## Reporting a vulnerability

Please report security issues privately through [GitHub Security Advisories](../../security/advisories/new) instead of opening a public issue. Include reproduction steps, the affected module or endpoint, and any suggested mitigation.

## Security model & operational scope

- **Local-only web server:** `foreman.py serve` binds to `127.0.0.1:8766` by default and includes no remote multi-user authentication; do not expose it directly to untrusted networks.
- **Credentials & secrets:** OpenCode HTTP Basic Auth credentials (`FOREMAN_OPENCODE_PASSWORD` or local `opencode` `service.json`), `secrets.json`, and local `foreman.json` configuration (device serials and paths) are never committed to git.
- **Repository & device isolation:** Coding and repair agents operate on `foreman/work` branches under advisory `RepoLock` locks rather than directly mutating `main`, and Tier 3 emulator gates bind strictly to `emulator-5554` under `EMU_LOCK`.
- **Static path boundaries:** HTTP file and screenshot routes validate normalized paths to prevent directory-traversal reads outside configured bundle and app roots.
