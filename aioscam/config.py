"""
Configuration module for AioScam framework

Supports 3 environment modes via .env file or environment variables:
- debug: Full detailed logging (DEBUG level)
- test: All errors shown (WARNING level)
- prod: Only critical errors (ERROR level)
"""

import logging
import os
from enum import Enum
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv


def _nearest_env_file(start: Path) -> Optional[Path]:
    """The closest ``.env`` at ``start`` or in any directory above it."""
    for directory in (start, *start.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            return candidate
    return None


def _load_env_files() -> None:
    """
    Load ``.env`` for the running bot without leaking another project's secrets.

    Lookup order (existing environment variables always win):

    1. the nearest ``.env`` at or above the current working directory — the
       bot project that is actually being run;
    2. the nearest ``.env`` above the installed package (the historical
       behaviour, kept for bots whose service does not set a working
       directory) — except a ``.env`` lying next to the ``aioscam`` package
       itself. That one belongs to the framework's own source checkout: with
       an editable install it used to hand the framework's development bot
       token to every other project importing aioscam.

    Set ``AIOSCAM_NO_DOTENV=1`` to disable all of this and manage the
    environment yourself.

    Only ``dotenv.load_dotenv`` is used, and any failure here is swallowed:
    reading an optional file must never break ``import aioscam`` (applications
    and their tests may replace the ``dotenv`` module with a minimal stub).
    """
    if os.getenv("AIOSCAM_NO_DOTENV", "").strip().lower() in ("1", "true", "yes"):
        return

    try:
        cwd_env = _nearest_env_file(Path.cwd())
        if cwd_env is not None:
            load_dotenv(cwd_env)

        package_dir = Path(__file__).resolve().parent
        package_env = _nearest_env_file(package_dir.parent)
        if (
            package_env is not None
            and package_env != cwd_env
            # The checkout root of an editable/source install: not ours to read
            # unless it is also the project being run (covered by step 1).
            and package_env.parent != package_dir.parent
        ):
            load_dotenv(package_env)
    except Exception as exc:  # pragma: no cover - depends on the host environment
        logging.getLogger(__name__).debug("Skipping .env loading: %s", exc)


_load_env_files()


class EnvMode(str, Enum):
    """Environment modes"""
    DEBUG = "debug"
    TEST = "test"
    PROD = "prod"


# Log level mapping
LOG_LEVELS = {
    EnvMode.DEBUG: logging.DEBUG,
    EnvMode.TEST: logging.WARNING,
    EnvMode.PROD: logging.ERROR,
}

# Log format per mode
LOG_FORMATS = {
    EnvMode.DEBUG: "%(asctime)s - %(name)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s",
    EnvMode.TEST: "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    EnvMode.PROD: "%(asctime)s - %(levelname)s - %(message)s",
}


class Config:
    """
    Framework configuration
    
    Usage:
        config = Config()
        print(config.env_mode)  # debug | test | prod
        print(config.bot_token)  # token from env
        
        # Setup logging
        config.setup_logging()
    """
    
    def __init__(
        self,
        env_mode: Optional[str] = None,
        log_level: Optional[int] = None,
        bot_token: Optional[str] = None,
        api_url: Optional[str] = None,
    ):
        self._env_mode = self._get_env_mode(env_mode)
        self._log_level = log_level or LOG_LEVELS[self._env_mode]
        self._log_format = LOG_FORMATS[self._env_mode]
        
        # Required
        self.bot_token = bot_token or os.getenv("MAX_BOT_TOKEN", "")
        if not self.bot_token:
            raise ValueError(
                "MAX_BOT_TOKEN is not set!\n"
                "Please set it in .env file or MAX_BOT_TOKEN environment variable"
            )
        
        # Optional
        self.api_url = api_url or os.getenv("AIOSCAM_API_URL", "https://platform-api2.max.ru")
    
    @property
    def env_mode(self) -> EnvMode:
        """Get current environment mode"""
        return self._env_mode
    
    @property
    def log_level(self) -> int:
        """Get configured log level"""
        return self._log_level
    
    @property
    def log_format(self) -> str:
        """Get configured log format"""
        return self._log_format
    
    def _get_env_mode(self, env_mode: Optional[str] = None) -> EnvMode:
        """Determine environment mode"""
        return _resolve_env_mode(env_mode)

    def setup_logging(self, logger_name: str = "aioscam") -> logging.Logger:
        """
        Setup logging for the framework

        Args:
            logger_name: Root logger name (default: 'aioscam')

        Returns:
            Configured logger
        """
        return _apply_logging(logger_name, self._log_level, self._log_format, force_level=True)

    def __repr__(self) -> str:
        return (
            f"Config(env_mode={self._env_mode.value!r}, "
            f"log_level={logging.getLevelName(self._log_level)}, "
            f"api_url={self.api_url!r})"
        )


def _resolve_env_mode(env_mode: Optional[str] = None) -> EnvMode:
    """AIOSCAM_ENV (or an explicit value) → EnvMode; unknown values mean prod."""
    mode = (env_mode or os.getenv("AIOSCAM_ENV", "prod")).lower()
    try:
        return EnvMode(mode)
    except ValueError:
        # Not logging.warning(): on a root logger without handlers it calls
        # basicConfig() and the application's own logging setup stops working.
        logging.getLogger(__name__).warning("Invalid AIOSCAM_ENV=%r, defaulting to 'prod'", mode)
        return EnvMode.PROD


def _apply_logging(logger_name: str, level: int, fmt: str, force_level: bool) -> logging.Logger:
    """
    Configure the framework logger.

    * The level is applied when ``force_level`` is set or the logger has no
      level of its own yet — an application that already called
      ``logging.getLogger("aioscam").setLevel(...)`` keeps its choice.
    * Our own StreamHandler is added only when nothing would print the
      records otherwise. If the application configured the root logger
      (``logging.basicConfig`` etc.), records propagate there and a second
      handler here would print every line twice.
    """
    logger = logging.getLogger(logger_name)
    if force_level or logger.level == logging.NOTSET:
        logger.setLevel(level)

    if not logger.handlers and not logging.getLogger().handlers:
        handler = logging.StreamHandler()
        handler.setLevel(level)
        handler.setFormatter(logging.Formatter(fmt))
        logger.addHandler(handler)

    return logger


def setup_framework_logging(logger_name: str = "aioscam") -> logging.Logger:
    """
    Configure framework logging from ``AIOSCAM_ENV`` alone.

    Unlike :class:`Config`, this needs no bot token, so ``Dispatcher()`` works
    when the token is passed straight to ``Bot(token=...)`` and is absent from
    the environment. ``AIOSCAM_ENV`` set explicitly always decides the level;
    otherwise a level the application already chose is respected.
    """
    mode = _resolve_env_mode()
    return _apply_logging(
        logger_name,
        LOG_LEVELS[mode],
        LOG_FORMATS[mode],
        force_level="AIOSCAM_ENV" in os.environ,
    )


# Global config instance (lazy loaded)
_config: Optional[Config] = None


def get_config(
    env_mode: Optional[str] = None,
    bot_token: Optional[str] = None,
) -> Config:
    """
    Get or create global configuration

    Args:
        env_mode: Override environment mode
        bot_token: Override bot token

    Returns:
        Config instance
    """
    global _config
    if _config is None:
        _config = Config(env_mode=env_mode, bot_token=bot_token)
    return _config
