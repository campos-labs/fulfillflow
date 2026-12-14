"""Restricted Core CLI for exceptional reassignment."""

import argparse
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from fulfillflow.asyncio_support import run_async
from fulfillflow.config import DatabaseSettings
from fulfillflow.contracts.problems import ServiceProblemError
from fulfillflow.db import Database
from fulfillflow.occurrences.public import reassign_occurrence
from fulfillflow.occurrences.schemas import OccurrenceChange, OccurrenceRead
from fulfillflow.shared import SystemClock


async def reassign(args: argparse.Namespace) -> OccurrenceRead:
    command = OccurrenceChange(
        operation_id=args.operation_id, expected_version=args.expected_version, content=args.reason
    )
    database = Database.from_settings(DatabaseSettings())
    try:
        async with database.session() as session:
            return await reassign_occurrence(
                session,
                SystemClock(),
                args.occurrence_id,
                command,
                assignee_id=args.assignee_id,
                executor=args.executor,
            )
    finally:
        await database.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    cli = parser.add_subparsers(required=True)
    command = cli.add_parser("reassign", help="Transfer an occurrence in progress")
    command.add_argument("--occurrence-id", type=UUID, required=True)
    command.add_argument("--assignee-id", type=UUID, required=True)
    command.add_argument("--operation-id", type=UUID, required=True)
    command.add_argument("--expected-version", type=int, required=True)
    command.add_argument("--executor", required=True)
    command.add_argument("--reason", required=True)
    args = parser.parse_args()
    try:
        result = run_async(reassign(args))
    except ServiceProblemError as error:
        raise SystemExit(f"{error.code}: {error.detail}") from None
    except (ValidationError, ValueError):
        raise SystemExit("Invalid reassignment arguments") from None
    except SQLAlchemyError:
        raise SystemExit(
            "Core could not confirm reassignment. Retry with the same operation ID."
        ) from None
    print(f"Occurrence {result.id} assigned to {result.assignee_id} at version {result.version}")


if __name__ == "__main__":
    main()
