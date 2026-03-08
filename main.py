#!/usr/bin/env python3
"""
Entry point for the Polymarket Market Maker.

Usage:
    python main.py               # paper mode (default)
    python main.py --profile paper
    MM_MODE=paper python main.py
"""

import argparse
import asyncio
import sys

# Ensure src/ is on the path when running without install
sys.path.insert(0, "src")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Polymarket Market Maker")
    parser.add_argument(
        "--profile",
        choices=["paper", "staging", "prod"],
        default=None,
        help="Config profile to use (default: MM_MODE env or 'paper')",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    from mm.bootstrap import main
    asyncio.run(main(profile=args.profile))
