"""Create an active DineBook administrator from a trusted shell."""

import argparse
import getpass
import sys

from pydantic import ValidationError

from app.db.database import SessionLocal
from app.services.admin_accounts import (
    AdminEmailAlreadyInUseError,
    create_admin_account,
)


def parse_args() -> argparse.Namespace:
    """Parse the command-line arguments for provisioning an administrator."""
    parser = argparse.ArgumentParser(description="Provision a DineBook administrator.")
    parser.add_argument("--name", required=True, help="Administrator display name")
    parser.add_argument("--email", required=True, help="Administrator email address")
    return parser.parse_args()


def main() -> int:
    """Create or update an administrator account from the command line and return the exit code."""
    args = parse_args()
    password = getpass.getpass("Admin password: ")
    confirmation = getpass.getpass("Confirm admin password: ")
    if password != confirmation:
        print("Passwords do not match.", file=sys.stderr)
        return 2

    with SessionLocal() as db:
        try:
            result = create_admin_account(db, name=args.name, email=args.email, password=password)
        except ValidationError as exc:
            # Pydantic's errors identify invalid fields but never echo values.
            for error in exc.errors():
                print(f"Invalid {error['loc'][-1]}: {error['msg']}", file=sys.stderr)
            return 2
        except AdminEmailAlreadyInUseError:
            print("An account with that email already exists.", file=sys.stderr)
            return 1

    if result.created:
        print("Administrator account created.")
    else:
        print("Administrator account already exists; no changes made.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
