from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any

from google.cloud import bigquery
from pydantic import BaseModel


def _serialize(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return _serialize(value.model_dump())
    if isinstance(value, list):
        return [_serialize(v) for v in value]
    if isinstance(value, dict):
        return {k: _serialize(v) for k, v in value.items()}
    return value


def _rows_to_json(rows: Sequence[BaseModel]) -> list[dict[str, Any]]:
    return [_serialize(r.model_dump()) for r in rows]


def _dedupe_by_keys(
    rows: Sequence[BaseModel], merge_keys: Sequence[str]
) -> list[BaseModel]:
    """Keep the last occurrence per merge-key tuple. BQ MERGE requires unique keys in staging."""
    seen: dict[tuple, BaseModel] = {}
    for r in rows:
        key = tuple(getattr(r, k) for k in merge_keys)
        seen[key] = r
    return list(seen.values())


def _staging_schema(
    rows: Sequence[dict[str, Any]], target_schema: Sequence[bigquery.SchemaField]
) -> list[bigquery.SchemaField]:
    """Explicit staging schema for partial-update dicts.

    Target columns keep the target's type; autodetect would load an all-NULL column as
    STRING, which can't be assigned to an INT64/FLOAT64 target. Staging-only columns
    (e.g. `captured_at`) are typed from their values.
    """
    target = {f.name: f for f in target_schema}
    schema: list[bigquery.SchemaField] = []
    for name in dict.fromkeys(k for r in rows for k in r):
        if name in target:
            f = target[name]
            mode = "REPEATED" if f.mode == "REPEATED" else "NULLABLE"
            schema.append(bigquery.SchemaField(name, f.field_type, mode=mode, fields=f.fields))
            continue
        value = next((r[name] for r in rows if r.get(name) is not None), None)
        if isinstance(value, datetime):
            bq_type = "TIMESTAMP"
        elif isinstance(value, str):
            bq_type = "STRING"
        else:
            raise TypeError(f"can't type staging-only column {name!r} from {value!r}")
        schema.append(bigquery.SchemaField(name, bq_type))
    return schema


class BigQueryClient:
    """Thin wrapper that MERGEs pydantic rows into a target table via staging."""

    def __init__(
        self,
        project: str,
        dataset: str,
        location: str = "us-central1",
        client: bigquery.Client | None = None,
    ):
        self.project = project
        self.dataset = dataset
        self.location = location
        self._client = client or bigquery.Client(project=project, location=location)

    def _table(self, name: str) -> str:
        return f"`{self.project}.{self.dataset}.{name}`"

    def table_exists(self, name: str) -> bool:
        """True if `name` (table or view) exists in this dataset.

        Lets optional phases (excitement) and read-only queries degrade gracefully on
        datasets where the operator hasn't applied that part of the DDL yet.
        """
        from google.api_core.exceptions import NotFound

        try:
            self._client.get_table(f"{self.project}.{self.dataset}.{name}")
        except NotFound:
            return False
        return True

    def merge_rows(
        self,
        *,
        table: str,
        rows: Sequence[BaseModel],
        merge_keys: Sequence[str],
        update_fields: Sequence[str],
        insert_fields: Sequence[str],
        partition_filter: str | None = None,
    ) -> int:
        """MERGE `rows` into `{dataset}.{table}` using `merge_keys` as the match.

        - `update_fields`: columns updated on match.
        - `insert_fields`: all columns inserted on no-match. Must include `merge_keys`.
        - `partition_filter`: optional SQL fragment ANDed into the ON clause for
          tables declared with `require_partition_filter=TRUE` (e.g.
          `"T.collected_date = DATE('2026-05-12')"`).
        Returns the number of rows staged.
        """
        if not rows:
            return 0
        rows = _dedupe_by_keys(rows, merge_keys)
        staging_name = f"_staging_{table}_{uuid.uuid4().hex[:8]}"
        staging_ref = f"{self.project}.{self.dataset}.{staging_name}"
        target_ref = f"{self.project}.{self.dataset}.{table}"

        target_schema = self._client.get_table(target_ref).schema
        load_cfg = bigquery.LoadJobConfig(
            source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
            schema=target_schema,
        )
        ndjson = "\n".join(_dump_json_line(r) for r in _rows_to_json(rows))
        load_job = self._client.load_table_from_file(
            file_obj=_str_to_filelike(ndjson),
            destination=staging_ref,
            job_config=load_cfg,
        )
        load_job.result()

        try:
            on_parts = [f"T.{k} = S.{k}" for k in merge_keys]
            if partition_filter:
                on_parts.append(partition_filter)
            on_clause = " AND ".join(on_parts)
            update_clause = ", ".join(f"{c} = S.{c}" for c in update_fields)
            insert_cols = ", ".join(insert_fields)
            insert_vals = ", ".join(f"S.{c}" for c in insert_fields)
            sql = f"""
            MERGE `{target_ref}` T
            USING `{staging_ref}` S
            ON {on_clause}
            WHEN MATCHED THEN UPDATE SET {update_clause}
            WHEN NOT MATCHED THEN INSERT ({insert_cols}) VALUES ({insert_vals})
            """
            self._client.query(sql).result()
        finally:
            self._client.delete_table(staging_ref, not_found_ok=True)
        return len(rows)

    def update_from_dicts(
        self,
        *,
        table: str,
        rows: Sequence[dict[str, Any]],
        merge_keys: Sequence[str],
        update_clause_sql: str,
    ) -> int:
        """Stage `rows` (plain dicts) and run UPDATE … FROM staging … WHERE keys match.

        `update_clause_sql` is a SET-clause body referencing `T.` and `S.`, e.g.
        "T.channel_id = COALESCE(S.channel_id, T.channel_id), T.last_collected_at = S.last_collected_at".
        Rows are inserted only into staging; the target table is updated in place.
        """
        if not rows:
            return 0
        # Dedupe by merge_keys (last-write-wins) so the UPDATE never sees ambiguous matches.
        seen: dict[tuple, dict[str, Any]] = {}
        for r in rows:
            key = tuple(r.get(k) for k in merge_keys)
            seen[key] = r
        rows = list(seen.values())
        staging_name = f"_staging_{table}_{uuid.uuid4().hex[:8]}"
        staging_ref = f"{self.project}.{self.dataset}.{staging_name}"
        target_ref = f"{self.project}.{self.dataset}.{table}"

        load_cfg = bigquery.LoadJobConfig(
            source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
            schema=_staging_schema(rows, self._client.get_table(target_ref).schema),
        )
        ndjson = "\n".join(_dump_json_line(_serialize(r)) for r in rows)
        load_job = self._client.load_table_from_file(
            file_obj=_str_to_filelike(ndjson),
            destination=staging_ref,
            job_config=load_cfg,
        )
        load_job.result()

        try:
            on_clause = " AND ".join(f"T.{k} = S.{k}" for k in merge_keys)
            sql = f"""
            UPDATE `{target_ref}` T
            SET {update_clause_sql}
            FROM `{staging_ref}` S
            WHERE {on_clause}
            """
            self._client.query(sql).result()
        finally:
            self._client.delete_table(staging_ref, not_found_ok=True)
        return len(rows)

    def query(
        self, sql: str, params: dict[str, Any] | None = None, *, location: str | None = None
    ) -> list[dict[str, Any]]:
        """Run `sql` and return rows as dicts.

        `location` overrides the client's dataset location for queries that only touch
        tables elsewhere (the GDELT public dataset is in the US multi-region; BigQuery
        can't join across locations, so such queries must not reference our dataset).
        """
        job_config = None
        if params:
            qparams = [_to_query_param(k, v) for k, v in params.items()]
            job_config = bigquery.QueryJobConfig(query_parameters=qparams)
        job = self._client.query(sql, job_config=job_config, location=location or self.location)
        return [dict(row) for row in job.result()]


def _dump_json_line(d: dict[str, Any]) -> str:
    import json

    return json.dumps(d, separators=(",", ":"), ensure_ascii=False)


def _str_to_filelike(s: str):
    import io

    return io.BytesIO(s.encode("utf-8"))


def _to_query_param(
    name: str, value: Any
) -> bigquery.ScalarQueryParameter | bigquery.ArrayQueryParameter:
    if isinstance(value, (list, tuple)):
        return bigquery.ArrayQueryParameter(name, "STRING", [str(v) for v in value])
    if isinstance(value, bool):
        return bigquery.ScalarQueryParameter(name, "BOOL", value)
    if isinstance(value, int):
        return bigquery.ScalarQueryParameter(name, "INT64", value)
    if isinstance(value, float):
        return bigquery.ScalarQueryParameter(name, "FLOAT64", value)
    if isinstance(value, datetime):
        return bigquery.ScalarQueryParameter(name, "TIMESTAMP", value)
    if isinstance(value, date):
        return bigquery.ScalarQueryParameter(name, "DATE", value)
    return bigquery.ScalarQueryParameter(name, "STRING", str(value))
