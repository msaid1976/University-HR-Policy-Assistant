# Security

## Reporting a problem

Please report security problems privately to the repository owner, through GitHub's **Security** tab if
enabled. Do not open a public issue, and never include real keys or personal data in a report.

## Protections in the application

- Sign-in with hashed passwords, lockout, short-lived sessions and roles.
- Policies filtered by the user's attributes.
- Layered guards against prompt injection, jailbreaks, harmful content and requests for other people's data;
  they fail closed.
- Identifiers masked before text reaches a model or storage.
- No question or answer text in logs; an append-only audit log.
- Rate limits, token budgets and a circuit breaker.
- Security headers, request size limits and safe error messages.

## Your responsibilities when you run it

- Keep keys in `.env` (development) or your cloud's secret store. Never commit them.
- Remove the development `admin` account before real users.
- Complete the actions in [production readiness](docs/production-readiness.md), including a privacy impact assessment.
- Scan before pushing:

```powershell
docker run --rm --network none -v "${PWD}:/repo:ro" ghcr.io/gitleaks/gitleaks:v8.28.0 git /repo --redact=100
```

## Known limits

No multi-factor sign-in or password self-service yet. Names and free-text health or complaint details are not
masked. The application has not been deployed or penetration-tested in a real cloud environment.
