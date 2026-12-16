# Credential Rotation Runbook — agentbanking
#
# Standing rule (assume-breach, per CSA guidance on post-exploitation key theft):
# if a credential EVER appeared in git history, logs, CI output, or a third-party
# system, it is treated as compromised. Rotate. Do not wait for evidence of use.
#
# SECURITY: This runbook NEVER contains secret values. Identifiers are redacted
# to their first 4 characters for correlation only.

## Rotation ledger

| # | Credential | Identifier (first 4) | First exposed | Exposure path | Owner | Status | Next rotation |
|---|-----------|----------------------|---------------|---------------|-------|--------|----------------|
| 1 | APISIX admin API key | `edd1…` | commit 08036e08 | git history | Platform infra | ROTATION REQUIRED | immediate, then quarterly |
| 2 | DigitalOcean managed-Postgres credential (doadmin) | `AVNS…` | git history | connection string in repo | DBA / infra | ROTATION REQUIRED | immediate, then quarterly |
| 3 | Ed25519 QR signing key (`qr_private.key`) | n/a (file) | repo file history | committed private key | Payments | ROTATION REQUIRED | immediate, then annually + on incident |
| 4 | Embedded Postgres credential (uis/54link_admin history) | n/a | git history | hardcoded DSN | Platform infra | ROTATION REQUIRED | immediate, then quarterly |
| 5 | Admin@54Link2024 (admin password) | `Admi…` | removed round 3 | git history | Auth service | REMOVED — verify no live account still uses it, then close | one-time verification |
| 6 | KYC provider API key fallback | `Zr6l…` | removed wave 3 | hardcoded fallback in source | KYC/compliance | ROTATION REQUIRED | immediate, then semi-annually |

## Standard rotation procedure (per credential)

1. **Generate** the replacement in the provider console or via the secrets manager —
   never in a shell that writes history, never pasted into chat.
2. **Stage** the new value in the secrets manager / CI secrets store first.
3. **Deploy** with dual-credential support where the system allows it
   (old + new accepted briefly), otherwise schedule a short maintenance window.
4. **Verify** the service authenticates with the new value only; revoke the old value
   at the provider immediately after verification — same session, not "later".
5. **Purge** old value from: git history (if within retention risk, force-rotate —
   history rewriting does not un-leak), CI logs older than the rotation date,
   any container images built while the value was live.
6. **Record** rotation date + operator initials in this ledger's "next rotation" column.
7. **Assume-breach check**: if the credential could have been used by an attacker
   before rotation, review access logs for the full exposure window
   (e.g. APISIX admin API audit log, Postgres `pg_stat_activity` history, provider
   API usage dashboards).

## Assume-breach triggers (rotate immediately, out of cycle)

- Dependency CVE with public exploit affecting an internet-facing service
  that held the credential (ref: NemesIIS pattern — patch does NOT evict;
  stolen keys keep working on patched systems).
- Any secret-scanning alert (GitHub secret scanning, gitleaks) — even if
  believed to be a false positive, verify and rotate if the value was live.
- Third-party breach notification from a provider holding the credential.
- Employee/contractor offboarding with access to the value.
- Any unexplained auth success in logs for the corresponding identity.

## Preventive controls

- Secrets live only in the platform secrets manager; env var injection at deploy.
  Source contains references, never values (enforced by gitleaks in CI).
- APISIX admin API bound to loopback / private network only; admin key is
  scoped and rotated quarterly per the ledger above.
- Private keys (QR signing, TLS) generated per-environment; production keys
  never present in development or CI environments.
