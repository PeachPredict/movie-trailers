from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from google.cloud.bigquery import SchemaField

from movie_trailers.clients.bigquery import BigQueryClient

TARGET = [
    SchemaField("id", "STRING", mode="REQUIRED"),
    SchemaField("resolved_at", "DATE"),
    SchemaField("lag_days", "INTEGER"),
    SchemaField("blocked", "STRING", mode="REPEATED"),
]


def _staged_schema(rows):
    client = MagicMock()
    client.get_table.return_value.schema = TARGET
    bq = BigQueryClient(project="p", dataset="d", client=client)
    bq.update_from_dicts(table="t", rows=rows, merge_keys=["id"], update_clause_sql="T.x = S.x")
    cfg = client.load_table_from_file.call_args.kwargs["job_config"]
    assert not cfg.autodetect
    return {f.name: (f.field_type, f.mode) for f in cfg.schema}


def test_all_null_column_keeps_target_type():
    # Only misses to resolve: every lag is NULL. Autodetect staged it as STRING.
    schema = _staged_schema([
        {"id": "a", "resolved_at": "2026-12-28", "lag_days": None, "blocked": []},
        {"id": "b", "resolved_at": "2026-12-28", "lag_days": None, "blocked": ["DE"]},
    ])
    assert schema == {
        "id": ("STRING", "NULLABLE"),
        "resolved_at": ("DATE", "NULLABLE"),
        "lag_days": ("INTEGER", "NULLABLE"),
        "blocked": ("STRING", "REPEATED"),
    }


def test_staging_only_timestamp_column():
    schema = _staged_schema([{"id": "a", "captured_at": datetime(2026, 12, 28, tzinfo=UTC)}])
    assert schema["captured_at"] == ("TIMESTAMP", "NULLABLE")


def test_untypable_staging_only_column_fails_loudly():
    with pytest.raises(TypeError, match="mystery"):
        _staged_schema([{"id": "a", "mystery": None}])
