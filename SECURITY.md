# Security Policy

BASTION's maintainer takes security reports seriously. This document describes
how to disclose vulnerabilities and what to expect in return.

## Supported Versions

Security fixes are released for the following versions:

| Version | Supported          |
| ------- | ------------------ |
| 0.7.x   | :white_check_mark: |
| < 0.7   | :x:                |

Older versions receive no updates. Please upgrade before reporting issues
against unsupported releases.

## Reporting a Vulnerability

**GitHub Private Security Advisory**

Open a private advisory at
[github.com/cypwin/bastion/security/advisories/new](https://github.com/cypwin/bastion/security/advisories/new).
GitHub's private advisory flow keeps the report confidential until a fix is
ready, and makes CVE coordination straightforward. This is the only reporting
channel — please do not open public issues for security reports.

**There is no bug bounty.** This is a single-developer, MIT-licensed personal
project. Reports are welcome and credited (see [Credit](#credit)), but there is
no monetary reward, and unsolicited invoices will be ignored.

The [threat model](docs/security.md#threat-model) is published in the Security
Guide — please read it before reporting, so in-scope vs out-of-scope is clear.

**What to include in your report**

- Affected version(s) and commit hash if you have it
- Component: proxy / admin API / A2A / scheduler / audit / etc.
- Reproduction steps or proof-of-concept — **verified by you, not just
  model-generated.** If you used an AI tool to find or draft the report,
  please say so and confirm you reproduced the issue on a real instance first.
  Unverified, AI-generated "vulnerabilities" that do not reproduce will be
  closed without further triage.
- Impact assessment (what does the attacker gain?)
- Any suggested mitigation

Please do **not** file a public GitHub issue for security reports.

## Scope

### In scope

- Authentication or authorization bypass on `/broker/*`, `/a2a/*`, or the
  proxy catch-all (`/api/*`, `/v1/*`)
- Remote code execution, SSRF, path traversal, or injection
- Rate-limit bypass or `trusted_proxies` bypass
- Information disclosure via audit logs, task store, or error messages
  (e.g., API tokens leaking into logs)
- Reading or changing A2A tasks or leases without a valid token
- **GPU/driver crash caused by a crafted HTTP request.** BASTION's purpose
  is to limit how the card is used; a request that gets past those limits
  and hangs the driver is a real security issue for any shared deployment.
- VRAM-exhaustion DoS that bypasses configured budget enforcement

### Out of scope

These are bugs — not vulnerabilities. Please file a regular issue.

- Vulnerabilities in Ollama itself (report upstream to the Ollama project)
- Issues requiring local administrator access or physical access to the host
- Denial of service via legitimate load without bypassing any configured
  limit
- Missing security headers on error responses
- Version disclosure in the `/broker/*` routes, such as `/broker/status` and
  `/broker/version`, and in the A2A agent card (intentional)
- Limits that the documentation names, such as the
  [routes that skip the queue](README.md#limits)
- One holder of a valid A2A token seeing another's tasks. BASTION does not
  tell users apart: every token opens all tasks

## Response

BASTION is maintained by a single developer. We aim to acknowledge reports
within a few business days, but cannot commit to hard SLAs. Investigation and
remediation timelines depend on severity and complexity. We'll keep you
informed as we triage, develop a fix, and coordinate disclosure.

## Safe Harbor

We will not pursue legal action against researchers who:

- Act in good faith and make a reasonable effort to avoid privacy violations,
  data destruction, or service disruption
- Test only against their own instances of BASTION
- Do not access, modify, or exfiltrate data belonging to other people
- Give us a reasonable opportunity to address the issue before public
  disclosure

This is not a formal legal license, but a good-faith commitment that
legitimate research is welcome.

## Credit

Unless you ask to remain anonymous, we will credit you in the advisory and in
`CHANGELOG.md`. If you want to be credited under a handle other than your real
name, just say so in your report.

## Known Limitations

Be honest about what this policy can and cannot promise:

- **Single developer.** One person triages, fixes, and releases. There is no
  security team and no on-call rotation.
- **No SLA.** Acknowledgement and fix timelines are best-effort, not
  contractual.
- **No third-party audit.** The code is self-reviewed. No external firm has
  audited BASTION, and no formal penetration test has been performed.
- **PyPI attestations are the only signature.** Since 0.6.0, PyPI keeps an
  attestation (PEP 740) for each file of a release. It says which repository
  and which workflow built the file, and PyPI shows it with the file's
  details.
- **Young project.** Before 1.0, a minor version may change settings, routes
  and defaults. The [changelog](CHANGELOG.md) says which.

## Policy currency

This policy was last reviewed on **2026-12-24** for BASTION `0.7.0`. It is
maintained in the repository and updated as the project evolves; the version
in `main` is authoritative.
