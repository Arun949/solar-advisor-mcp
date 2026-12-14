# Security

## Reporting a vulnerability

Please report security issues privately through GitHub: **Security → Report a vulnerability** on this repository. Do not open a public issue. You will get an answer within 7 days.

## What runs automatically

| Check | When | What it catches |
| --- | --- | --- |
| CodeQL (Python + GitHub Actions) | every push and PR, weekly | injection, unsafe deserialisation, workflow injection |
| pip-audit | every push and PR, weekly | known CVEs in installed dependencies |
| Bandit | every push and PR | risky Python patterns (subprocess, eval, weak crypto…) |
| gitleaks | every push and PR | API keys and tokens committed by mistake |
| Dependency review | every PR | new dependencies with known vulnerabilities |
| Dependabot | weekly | outdated Python packages, Actions and the Docker base image |

All third-party Actions are pinned to a full commit SHA, workflows default to read-only permissions, and checkouts do not keep credentials.

## Handling secrets

- API keys (e.g. `OPEN_METEO_API_KEY`, later RTE and ENTSO-E tokens) go in environment variables or GitHub Actions secrets, never in the code or the tariff YAML files.
- Customer meter data is personal data (GDPR). Do not commit real customer CSVs: `examples/` holds synthetic data only.
- The HTTP server has no authentication yet. Run it only on localhost or behind an authenticating reverse proxy until auth is added.
