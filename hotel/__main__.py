"""Command-line entry point for a single simulated hotel day."""
import argparse
import fcntl
import getpass
import logging
import os
from pathlib import Path
import time

from .runner import APIError, HotelAPI, HotelRunner

DEFAULT_URL = "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1"


def main():
    parser = argparse.ArgumentParser(description="Run the hotel simulator for one day.")
    parser.add_argument("--url", default=os.getenv("HOTEL_API_URL", DEFAULT_URL))
    parser.add_argument("--state", type=Path, default=Path(".hotel-run.json"))
    parser.add_argument("--overrides", type=Path, default=Path("notice-overrides.json"))
    parser.add_argument("--resume", action="store_true", help="Resume a checkpoint from this active day.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    key = os.getenv("HOTEL_API_KEY") or getpass.getpass("Hotel API key: ")
    if not key.strip():
        parser.error("Provide the hotel API key")
    if args.resume and not args.state.is_file():
        parser.error("--resume requires a checkpoint from the active hotel day")
    try:
        with args.state.with_suffix(args.state.suffix + ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                parser.error(f"A runner is already using {args.state}")
            runner = HotelRunner(HotelAPI(args.url, key.strip()), args.state, args.overrides, args.resume)
            logging.info("Watching the hotel day%s", " from checkpoint" if args.resume else "")
            failures = 0
            while True:
                try:
                    if not runner.cycle():
                        logging.info("Hotel day finished")
                        return 0
                    if failures:
                        logging.info("Hotel API responding again. Operations resumed.")
                    failures = 0
                    time.sleep(0.45)
                except APIError as error:
                    if error.status in {401, 403, 404}:
                        logging.error("Hotel API access failed: %s", error)
                        return 1
                    failures += 1
                    logging.warning("Hotel API unavailable: %s. Retrying.", error)
                    time.sleep(min(failures, 4))
    except KeyboardInterrupt:
        logging.info("Stopped. Use --resume to continue the current day if a checkpoint exists.")
        return 130
    except (OSError, ValueError, KeyError) as error:
        logging.error("Hotel runner stopped: %s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
