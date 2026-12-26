"""Local v1 credential provisioning. No network management endpoint."""
import argparse
import json
import os
from pathlib import Path

from .config import Config
from .infrastructure import service_accounts as accounts
from .infrastructure.store_factory import create_store


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manage Super-Agent service accounts in the application database")
    parser.add_argument("--state-dir", type=Path, default=Path("log"))
    parser.add_argument("--config", type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    grant = actions.add_parser("grant", help="set or replace all grants, fencing previous work")
    grant.add_argument("--project", action="append", required=True)
    grant.add_argument("--scope", action="append", choices=accounts.SCOPES, required=True)
    grant.add_argument("--expires", required=True, help="ISO 8601 timestamp with timezone")
    for command in (grant, actions.add_parser("rotate"), actions.add_parser("revoke")):
        command.add_argument("client")
    args = parser.parse_args(argv)
    if not accounts.CLIENT.fullmatch(args.client):
        parser.error("Invalid client ID")
    token = os.environ.get("SUPER_AGENT_V1_PROVISION_TOKEN", "")
    if args.action != "revoke" and not accounts.TOKEN.fullmatch(token):
        parser.error("Set SUPER_AGENT_V1_PROVISION_TOKEN to a random URL-safe credential of 43 to 128 characters")
    url = os.environ.get("SUPER_AGENT_DATABASE_URL")
    if not url and not (args.state_dir / "super-agent.sqlite").is_file():
        parser.error("Select an initialized state directory or set SUPER_AGENT_DATABASE_URL")
    try:
        cfg = Config(**json.loads(args.config.read_text(encoding="utf-8-sig"))) if args.config else None
        store = create_store(args.state_dir, url, config=cfg)
        try:
            if args.action == "grant":
                accounts.configure(store, args.client, token, args.project, args.scope, args.expires)
            else:
                accounts.change_token(store, args.client, token if args.action == "rotate" else None)
        finally:
            store.close()
    except Exception:
        # Driver exceptions may contain connection details and credential fingerprints.
        parser.exit(1, "Update failed. Check database, project, client, expiration and credential uniqueness.\n")
    print("Service account updated.")


if __name__ == "__main__":
    main()
