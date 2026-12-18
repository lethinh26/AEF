import argparse
import asyncio

from aeo_worker.runtime import run_worker


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the AEO background worker.")
    parser.add_argument("--poll-interval", type=float, default=1.0)
    parser.add_argument(
        "--mission-runtime",
        action="store_true",
        help="Run the explicit protected mission worker installation instead of observer jobs.",
    )
    args = parser.parse_args()
    if args.mission_runtime:
        from aeo_worker.mission_runtime import run_installed_mission_worker

        asyncio.run(run_installed_mission_worker())
    else:
        asyncio.run(run_worker(poll_interval=args.poll_interval))


if __name__ == "__main__":
    main()
