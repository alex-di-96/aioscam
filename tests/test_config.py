"""aioscam.config: .env discovery, environment modes, Config and logging setup.

Every test works in a temporary directory with its own variables; the .env of
this checkout is never read.
"""

import logging
import os

import pytest

import aioscam.config as config
from aioscam import Config, EnvMode, get_config

VAR_A = "AIOSCAM_TEST_DOTENV_A"
VAR_B = "AIOSCAM_TEST_DOTENV_B"


@pytest.fixture
def scratch_env(monkeypatch):
    """Two variables that are absent now and are removed again after the test."""
    for name in (VAR_A, VAR_B):
        monkeypatch.setenv(name, "placeholder")  # registers the clean-up
        monkeypatch.delenv(name)
    monkeypatch.delenv("AIOSCAM_NO_DOTENV", raising=False)


@pytest.fixture
def recorded(monkeypatch, tmp_path):
    """Replace load_dotenv with a recorder; only files of this test are reported."""
    calls = []
    monkeypatch.setattr(config, "load_dotenv", lambda path=None: calls.append(path))
    monkeypatch.delenv("AIOSCAM_NO_DOTENV", raising=False)
    return lambda: [path for path in calls if tmp_path in path.parents]


@pytest.fixture
def scratch_logger():
    logger = logging.getLogger("aioscam.test_config_scratch")
    yield logger
    logger.handlers.clear()
    logger.setLevel(logging.NOTSET)


def _run_from(monkeypatch, cwd, package_root):
    """Pretend the bot runs in ``cwd`` with aioscam installed under ``package_root``."""
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(config, "__file__", str(package_root / "aioscam" / "config.py"))


def _write_env(directory, text):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ".env").write_text(text)
    return directory / ".env"


class TestNearestEnvFile:
    def test_file_in_the_start_directory(self, tmp_path):
        env = _write_env(tmp_path / "bot", "X=1\n")
        assert config._nearest_env_file(tmp_path / "bot") == env

    def test_nearest_ancestor_wins(self, tmp_path):
        _write_env(tmp_path / "workspace", "X=outer\n")
        inner = _write_env(tmp_path / "workspace" / "bot", "X=inner\n")
        deep = tmp_path / "workspace" / "bot" / "src" / "handlers"
        deep.mkdir(parents=True)
        assert config._nearest_env_file(deep) == inner

    def test_a_directory_named_dotenv_is_not_a_file(self, tmp_path):
        outer = _write_env(tmp_path / "workspace", "X=outer\n")
        (tmp_path / "workspace" / "bot" / ".env").mkdir(parents=True)
        assert config._nearest_env_file(tmp_path / "workspace" / "bot") == outer

    def test_nothing_found_inside_the_project(self, tmp_path):
        project = tmp_path / "bot"
        project.mkdir()
        found = config._nearest_env_file(project)
        assert found is None or tmp_path not in found.parents


class TestEnvFileOfTheRunningProject:
    def test_values_reach_the_environment(self, monkeypatch, tmp_path, scratch_env):
        project = tmp_path / "bot"
        _write_env(project, f"{VAR_A}=from-project\n")
        _run_from(monkeypatch, project, tmp_path / "site-packages")
        config._load_env_files()
        assert os.environ[VAR_A] == "from-project"

    def test_found_from_a_subdirectory(self, monkeypatch, tmp_path, scratch_env):
        project = tmp_path / "bot"
        _write_env(project, f"{VAR_A}=from-project\n")
        (project / "src").mkdir()
        _run_from(monkeypatch, project / "src", tmp_path / "site-packages")
        config._load_env_files()
        assert os.environ[VAR_A] == "from-project"

    def test_existing_environment_variable_wins(self, monkeypatch, tmp_path, scratch_env):
        project = tmp_path / "bot"
        _write_env(project, f"{VAR_A}=from-file\n{VAR_B}=only-in-file\n")
        monkeypatch.setenv(VAR_A, "from-shell")
        _run_from(monkeypatch, project, tmp_path / "site-packages")
        config._load_env_files()
        assert os.environ[VAR_A] == "from-shell"
        assert os.environ[VAR_B] == "only-in-file"

    def test_env_above_an_installed_package_is_a_fallback(self, monkeypatch, tmp_path, scratch_env):
        # A service without a working directory: /srv/bot/.env, package in /srv/bot/venv/...
        deploy = tmp_path / "srv" / "bot"
        _write_env(deploy, f"{VAR_A}=from-deploy\n")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        _run_from(monkeypatch, elsewhere, deploy / "venv" / "lib" / "site-packages")
        config._load_env_files()
        assert os.environ[VAR_A] == "from-deploy"

    def test_project_env_takes_precedence_over_the_package_fallback(self, monkeypatch, tmp_path, scratch_env):
        deploy = tmp_path / "srv" / "bot"
        _write_env(deploy, f"{VAR_A}=from-deploy\n{VAR_B}=only-in-deploy\n")
        project = tmp_path / "project"
        _write_env(project, f"{VAR_A}=from-project\n")
        _run_from(monkeypatch, project, deploy / "venv" / "lib" / "site-packages")
        config._load_env_files()
        assert os.environ[VAR_A] == "from-project"
        assert os.environ[VAR_B] == "only-in-deploy"

    def test_framework_checkout_env_stays_private(self, monkeypatch, tmp_path, scratch_env):
        # Editable install: the .env next to the aioscam package holds the dev token.
        checkout = tmp_path / "framework"
        _write_env(checkout, f"{VAR_A}=framework-dev-token\n")
        other_project = tmp_path / "other_bot"
        other_project.mkdir()
        _run_from(monkeypatch, other_project, checkout)
        config._load_env_files()
        assert VAR_A not in os.environ

    def test_framework_checkout_env_is_used_when_it_is_the_project_being_run(self, monkeypatch, tmp_path, recorded):
        checkout = tmp_path / "framework"
        env = _write_env(checkout, "X=1\n")
        (checkout / "examples").mkdir()
        _run_from(monkeypatch, checkout / "examples", checkout)
        config._load_env_files()
        assert recorded() == [env]  # once, not once per lookup step

    def test_project_env_is_read_before_the_fallback(self, monkeypatch, tmp_path, recorded):
        deploy = tmp_path / "srv" / "bot"
        fallback = _write_env(deploy, "X=1\n")
        project = tmp_path / "project"
        own = _write_env(project, "X=2\n")
        _run_from(monkeypatch, project, deploy / "venv")
        config._load_env_files()
        assert recorded() == [own, fallback]

    @pytest.mark.parametrize("value", ["1", "true", "YES", " True "])
    def test_opt_out_values(self, monkeypatch, tmp_path, scratch_env, value):
        project = tmp_path / "bot"
        _write_env(project, f"{VAR_A}=from-project\n")
        _run_from(monkeypatch, project, tmp_path / "site-packages")
        monkeypatch.setenv("AIOSCAM_NO_DOTENV", value)
        config._load_env_files()
        assert VAR_A not in os.environ

    @pytest.mark.parametrize("value", ["", "0", "no", "false"])
    def test_other_values_do_not_opt_out(self, monkeypatch, tmp_path, scratch_env, value):
        project = tmp_path / "bot"
        _write_env(project, f"{VAR_A}=from-project\n")
        _run_from(monkeypatch, project, tmp_path / "site-packages")
        monkeypatch.setenv("AIOSCAM_NO_DOTENV", value)
        config._load_env_files()
        assert os.environ[VAR_A] == "from-project"

    def test_unreadable_env_never_breaks_the_import(self, monkeypatch, tmp_path):
        project = tmp_path / "bot"
        _write_env(project, "X=1\n")
        _run_from(monkeypatch, project, tmp_path / "site-packages")
        monkeypatch.delenv("AIOSCAM_NO_DOTENV", raising=False)

        def broken(path=None):
            raise OSError("permission denied")

        monkeypatch.setattr(config, "load_dotenv", broken)
        config._load_env_files()  # must not raise


class TestEnvMode:
    @pytest.mark.parametrize("value,mode", [
        ("debug", EnvMode.DEBUG), ("test", EnvMode.TEST), ("prod", EnvMode.PROD), ("DEBUG", EnvMode.DEBUG),
    ])
    def test_mode_from_the_environment(self, monkeypatch, value, mode):
        monkeypatch.setenv("AIOSCAM_ENV", value)
        assert Config(bot_token="t").env_mode is mode

    def test_default_is_prod(self, monkeypatch):
        monkeypatch.delenv("AIOSCAM_ENV", raising=False)
        assert Config(bot_token="t").env_mode is EnvMode.PROD

    def test_explicit_mode_beats_the_environment(self, monkeypatch):
        monkeypatch.setenv("AIOSCAM_ENV", "prod")
        assert Config(env_mode="debug", bot_token="t").env_mode is EnvMode.DEBUG

    def test_unknown_mode_falls_back_to_prod_with_a_warning(self, monkeypatch, caplog):
        monkeypatch.setenv("AIOSCAM_ENV", "production")
        # The warning belongs to the framework logger, whose level an earlier
        # prod-mode setup in this process may have raised to ERROR.
        with caplog.at_level(logging.WARNING, logger="aioscam"):
            cfg = Config(bot_token="t")
        assert cfg.env_mode is EnvMode.PROD
        assert "Invalid AIOSCAM_ENV='production'" in caplog.text

    def test_unknown_mode_does_not_configure_the_root_logger(self, monkeypatch):
        # logging.warning() on a bare root logger calls basicConfig(), after
        # which the application's own basicConfig() is silently ignored.
        root = logging.getLogger()
        monkeypatch.setattr(root, "handlers", [])
        monkeypatch.setenv("AIOSCAM_ENV", "production")
        assert Config(bot_token="t").env_mode is EnvMode.PROD
        assert root.handlers == []

    @pytest.mark.parametrize("mode,level,marker", [
        ("debug", logging.DEBUG, "%(filename)s:%(lineno)d"),
        ("test", logging.WARNING, "%(name)s"),
        ("prod", logging.ERROR, "%(levelname)s"),
    ])
    def test_level_and_format_follow_the_mode(self, mode, level, marker):
        cfg = Config(env_mode=mode, bot_token="t")
        assert cfg.log_level == level and marker in cfg.log_format

    def test_prod_log_lines_carry_no_logger_names(self):
        assert "%(name)s" not in Config(env_mode="prod", bot_token="t").log_format

    def test_explicit_log_level_beats_the_mode(self):
        assert Config(env_mode="prod", log_level=logging.INFO, bot_token="t").log_level == logging.INFO


class TestConfigValues:
    def test_missing_token_is_a_clear_error(self, monkeypatch):
        monkeypatch.delenv("MAX_BOT_TOKEN", raising=False)
        with pytest.raises(ValueError, match="MAX_BOT_TOKEN is not set"):
            Config()

    def test_empty_token_is_missing(self, monkeypatch):
        monkeypatch.setenv("MAX_BOT_TOKEN", "")
        with pytest.raises(ValueError, match="MAX_BOT_TOKEN"):
            Config()

    def test_token_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("MAX_BOT_TOKEN", "env-token")
        assert Config().bot_token == "env-token"

    def test_explicit_token_beats_the_environment(self, monkeypatch):
        monkeypatch.setenv("MAX_BOT_TOKEN", "env-token")
        assert Config(bot_token="explicit-token").bot_token == "explicit-token"

    def test_api_url_defaults_to_the_current_max_host(self, monkeypatch):
        monkeypatch.delenv("AIOSCAM_API_URL", raising=False)
        assert Config(bot_token="t").api_url == "https://platform-api2.max.ru"

    def test_api_url_from_the_environment_and_explicit(self, monkeypatch):
        monkeypatch.setenv("AIOSCAM_API_URL", "http://127.0.0.1:9000")
        assert Config(bot_token="t").api_url == "http://127.0.0.1:9000"
        assert Config(bot_token="t", api_url="http://127.0.0.1:9001").api_url == "http://127.0.0.1:9001"

    def test_repr_shows_settings_but_not_the_token(self, monkeypatch):
        monkeypatch.delenv("AIOSCAM_API_URL", raising=False)
        text = repr(Config(env_mode="test", bot_token="very-secret-token"))
        assert "env_mode='test'" in text and "log_level=WARNING" in text
        assert "https://platform-api2.max.ru" in text
        assert "very-secret-token" not in text


class TestGetConfig:
    def test_one_instance_per_process(self, monkeypatch):
        monkeypatch.setattr(config, "_config", None)
        first = get_config(env_mode="test", bot_token="token-1")
        second = get_config(env_mode="debug", bot_token="token-2")
        assert second is first
        assert (first.env_mode, first.bot_token) == (EnvMode.TEST, "token-1")

    def test_missing_token_does_not_poison_the_cache(self, monkeypatch):
        monkeypatch.setattr(config, "_config", None)
        monkeypatch.delenv("MAX_BOT_TOKEN", raising=False)
        with pytest.raises(ValueError):
            get_config()
        assert get_config(bot_token="token-later").bot_token == "token-later"


class TestLoggingSetup:
    def test_setup_logging_applies_the_mode_even_over_an_earlier_level(self, scratch_logger):
        scratch_logger.setLevel(logging.CRITICAL)
        returned = Config(env_mode="debug", bot_token="t").setup_logging(scratch_logger.name)
        assert returned is scratch_logger and scratch_logger.level == logging.DEBUG

    def test_own_handler_when_nothing_else_would_print(self, monkeypatch, scratch_logger):
        monkeypatch.setattr(logging.getLogger(), "handlers", [])
        cfg = Config(env_mode="debug", bot_token="t")
        cfg.setup_logging(scratch_logger.name)
        cfg.setup_logging(scratch_logger.name)  # e.g. two Dispatchers in one process
        (handler,) = scratch_logger.handlers
        assert handler.level == logging.DEBUG
        assert handler.formatter._fmt == cfg.log_format

    def test_no_handler_when_the_application_configured_logging(self, monkeypatch, scratch_logger):
        monkeypatch.setattr(logging.getLogger(), "handlers", [logging.NullHandler()])
        Config(env_mode="debug", bot_token="t").setup_logging(scratch_logger.name)
        assert scratch_logger.handlers == []

    def test_application_handler_on_the_framework_logger_is_kept_alone(self, monkeypatch, scratch_logger):
        monkeypatch.setattr(logging.getLogger(), "handlers", [])
        own = logging.NullHandler()
        scratch_logger.addHandler(own)
        Config(env_mode="debug", bot_token="t").setup_logging(scratch_logger.name)
        assert scratch_logger.handlers == [own]

    def test_framework_logging_needs_no_token(self, monkeypatch, scratch_logger):
        monkeypatch.delenv("MAX_BOT_TOKEN", raising=False)
        monkeypatch.setenv("AIOSCAM_ENV", "test")
        config.setup_framework_logging(scratch_logger.name)
        assert scratch_logger.level == logging.WARNING

    def test_explicit_aioscam_env_decides_the_level(self, monkeypatch, scratch_logger):
        scratch_logger.setLevel(logging.INFO)
        monkeypatch.setenv("AIOSCAM_ENV", "debug")
        config.setup_framework_logging(scratch_logger.name)
        assert scratch_logger.level == logging.DEBUG

    def test_without_aioscam_env_the_default_is_quiet_prod(self, monkeypatch, scratch_logger):
        monkeypatch.delenv("AIOSCAM_ENV", raising=False)
        config.setup_framework_logging(scratch_logger.name)
        assert scratch_logger.level == logging.ERROR
