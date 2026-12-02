# Security Policy

## Supported Versions

Security fixes target the current `main` branch and the latest tagged release.

## Reporting a Vulnerability

Please report security issues privately to Sonic Field Labs
(`contact@sonicfield.org`) before public disclosure. Include the affected
commit, local configuration, reproduction steps, and whether raw audio,
locations, or private listening traces can be exposed.

## Local-First Boundaries

- Akousmata binds to loopback by default and loads no remote models.
- Consent-scoped locations and restricted records are stripped or excluded from
  public projections and research export packs.
- Workspace-bound writes require matching workspace, generation, and store
  fingerprint headers.
