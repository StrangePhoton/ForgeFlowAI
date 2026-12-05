"""A capsys test must not leave later logs writing to a closed stream."""

import logging

import pytest
from forgeflow.api.app import create_app


def test_capsys_binds_the_application_log_stream(capsys: pytest.CaptureFixture[str]) -> None:
    del capsys
    create_app()
    logging.getLogger("forgeflow.api.app").info("during")


def test_following_test_can_log_after_capsys_closes_that_stream(
    capsys: pytest.CaptureFixture[str],
) -> None:
    logging.getLogger("forgeflow.domain.seed.persist").info("seed_persisted")
    captured = capsys.readouterr()
    assert "closed file" not in captured.err
    assert "closed file" not in captured.out
