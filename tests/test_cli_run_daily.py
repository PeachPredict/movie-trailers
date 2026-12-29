from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from movie_trailers import cli

SKIP = [
    "--skip-movies", "--skip-tv", "--skip-search", "--skip-stats", "--skip-news",
    "--skip-comments", "--skip-excitement", "--skip-transcripts", "--skip-sacnilk",
    "--skip-wikipedia",
]


@pytest.mark.parametrize("fails", [True, False])
def test_predictions_failure_does_not_block_box_office(monkeypatch, fails):
    settings = MagicMock(omdb_api_key=None, bq_dataset="d")
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    for name in ("TMDBClient", "YouTubeClient"):
        monkeypatch.setattr(cli, name, MagicMock())
    cli.YouTubeClient.return_value.quota_units_used = 0
    bq = MagicMock()
    bq.table_exists.side_effect = lambda name: name == "box_office_observations"
    monkeypatch.setattr(cli, "BigQueryClient", lambda **_: bq)
    detect = MagicMock(side_effect=RuntimeError("boom") if fails else None, return_value=[])
    monkeypatch.setattr("movie_trailers.content.findings.detect_findings", detect)
    for name in ("resolve_predictions", "record_predictions"):
        value = {"hits": 0, "misses": 0} if name.startswith("resolve") else 0
        monkeypatch.setattr(
            f"movie_trailers.content.predictions.{name}", MagicMock(return_value=value)
        )
    box = MagicMock(return_value=(1, 1))
    monkeypatch.setattr("movie_trailers.pipeline.box_office.run_box_office", box)

    result = CliRunner().invoke(cli.app, ["run-daily", *SKIP])

    box.assert_called_once()
    assert result.exit_code == (1 if fails else 0)
    logged = {r.phase: r.errors for r in bq.merge_rows.call_args.kwargs["rows"]}
    assert logged == {"predictions": int(fails), "box_office": 0}


def test_api_keys_never_reach_the_logs(capsys):
    import logging

    cli._configure_logging(verbose=True)
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    url = "https://x.test/?apikey=SECRET1&i=tt1 https://y.test/3?api_key=SECRET2 https://z.test/v3?q=a&key=SECRET3'"
    cli.log.warning("omdb.failed", error=url, monkey="a")
    out = capsys.readouterr().out
    assert "SECRET" not in out and "i=tt1" in out and out.count("***") == 3
