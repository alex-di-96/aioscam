#!/usr/bin/env python3
"""
AioScam Demo Bot - Production-ready launcher

Usage:
    # Run with .env configuration
    python run_bot.py

    # Override environment mode
    AIOSCAM_ENV=debug python run_bot.py   # Full debug logging
    AIOSCAM_ENV=test python run_bot.py    # Test mode (warnings)
    AIOSCAM_ENV=prod python run_bot.py    # Production (errors only)

    # Or pass it as an argument:
    python run_bot.py --env debug    # Same as AIOSCAM_ENV=debug
    python run_bot.py --env test     # Same as AIOSCAM_ENV=test
    python run_bot.py --env prod     # Same as AIOSCAM_ENV=prod
"""

import argparse
import asyncio
import os

from demo_bot import main as bot_main, PID_FILE, _check_single_instance


def parse_args():
    parser = argparse.ArgumentParser(description="AioScam Demo Bot")
    parser.add_argument(
        "--env",
        choices=["debug", "test", "prod"],
        help="Environment mode (overrides AIOSCAM_ENV)",
    )
    return parser.parse_args()


if __name__ == "__main__":
    _check_single_instance()

    args = parse_args()
    
    # Set environment variable if specified
    if args.env:
        os.environ["AIOSCAM_ENV"] = args.env
    
    try:
        asyncio.run(bot_main())
    except KeyboardInterrupt:
        print("\n👋 Бот остановлен")
    except Exception as e:
        print(f"\n❌ Ошибка: {e}")
    finally:
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
