import pytest

from ingest.__main__ import build_parser, check_config, main
from ingest.config import Settings


def test_version(capsys):
    with pytest.raises(SystemExit) as exit_info:
        build_parser().parse_args(["--version"])
    assert exit_info.value.code == 0
    assert "ingest 0.1.0" in capsys.readouterr().out


def test_command_is_required():
    with pytest.raises(SystemExit) as exit_info:
        main([])
    assert exit_info.value.code == 2


def test_load_initial_accepts_multiple_content_ids():
    args = build_parser().parse_args(["load-initial", "--content-id", "first", "--content-id", "second"])
    assert args.content_ids == ["first", "second"]


def test_finalize_ott_requires_integer_run_id():
    args = build_parser().parse_args(["finalize-ott", "--run-id", "42"])
    assert args.run_id == 42


def test_check_config_reports_missing_names_only(capsys):
    assert check_config(Settings(_env_file=None, content_db_dsn=None, data_dir=None)) == 1
    assert "CONTENT_DB_DSN, DATA_DIR" in capsys.readouterr().err


def test_check_config_does_not_print_secret(capsys):
    settings = Settings(_env_file=None, content_db_dsn="postgresql://writer:secret@db/content", data_dir="/data")
    assert check_config(settings) == 0
    assert "secret" not in capsys.readouterr().out
