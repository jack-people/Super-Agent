# Contributing

Use GitHub issues for reproducible bugs and feature proposals. Discuss substantial changes before implementing them.

## Setup and checks

Use Python 3.10 or later and Node.js. Start with the default simulation.

```sh
python -m pip install -r requirements-dev.txt
python -B -m unittest discover -s tests
node tests/test_dashboard.cjs
```

Optional PostgreSQL integration tests require a dedicated test database. See tests/test_repository_contract.py.

## Pull requests

Explain the problem, resulting behavior, and verification. Keep changes focused and update affected documentation. Record unresolved problems in Pending.md.

For code changes, add a dated record under .plan/ using .plan/_TEMPLATE.md. Review staged files for credentials, runtime data, private conversations, and backups before submitting.

## Push guard

Install the local pre-push secret guard before publishing changes. See [push security](docs/push-security.md) for setup and the dual-repository preflight command.
