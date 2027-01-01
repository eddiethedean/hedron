from __future__ import annotations

import pytest

from hedron_core.diagnostics import HedronError
from hedron_data.dask_source import DaskDataSource, require_dask
from hedron_data.plans import TransformPlan, TransformStep, apply_plan_in_memory
from hedron_data.sources import ColumnSchema, DataQuery

pytest.importorskip("dask")
pytest.importorskip("pandas")


def test_dask_positional_paging() -> None:
    dd = require_dask()
    import pandas as pd

    frame = dd.from_pandas(
        pd.DataFrame({"id": [10, 20, 30, 40], "value": [1, 2, 3, 4]}).set_index("id"),
        npartitions=1,
    )
    src = DaskDataSource(frame)
    page = src.fetch(DataQuery(offset=1, limit=2))
    assert len(page.rows) == 2
    # Positional page after non-RangeIndex must not use label .loc semantics.
    values = [row["value"] if isinstance(row, dict) else row for row in page.rows]
    assert values == [2, 3]
    assert page.total == 4


def test_dask_search_uses_configured_fields() -> None:
    dd = require_dask()
    import pandas as pd

    frame = dd.from_pandas(
        pd.DataFrame({"name": ["Alice", "Bob"]}),
        npartitions=1,
    )
    page = DaskDataSource(frame, search_fields=("name",)).fetch(DataQuery(search="alice"))
    assert page.total == 1
    assert page.rows == [{"name": "Alice"}]


def test_dask_search_without_fields_fails_closed() -> None:
    dd = require_dask()
    import pandas as pd

    frame = dd.from_pandas(pd.DataFrame({"name": ["Alice", "Bob"]}), npartitions=1)
    with pytest.raises(HedronError, match="HED-DATA-0012"):
        DaskDataSource(frame).fetch(DataQuery(search="Alice"))


def test_dask_request_allowlist_narrows_source_and_hides_secret() -> None:
    dd = require_dask()
    import pandas as pd

    frame = dd.from_pandas(pd.DataFrame({"public": ["ok"], "secret": ["S"]}), npartitions=1)
    src = DaskDataSource(
        frame,
        schema=(
            ColumnSchema(name="public", label="Public"),
            ColumnSchema(name="secret", label="Secret", secret=True),
        ),
        allowlisted_sort_fields=frozenset({"public", "secret"}),
        allowlisted_filter_fields=frozenset({"public", "secret"}),
        allowlisted_projection_fields=frozenset({"public", "secret"}),
    )
    with pytest.raises((HedronError, ValueError), match="allowlisted"):
        src.fetch(
            DataQuery(
                sort=(("secret", "asc"),),
                allowlisted_sort_fields=frozenset({"public"}),
            )
        )
    with pytest.raises(HedronError, match="Secret Dask fields"):
        src.fetch(DataQuery(projection=("secret",)))
    assert src.fetch(DataQuery()).rows == [{"public": "ok"}]


@pytest.mark.parametrize(
    "steps",
    [
        (TransformStep(op="filter", field="id", value=5), TransformStep(op="sample", value=2)),
        (TransformStep(op="search", value="last"), TransformStep(op="sample", value=1)),
        (
            TransformStep(op="sort", field="v", direction="asc"),
            TransformStep(op="sample", value=2),
        ),
        (
            TransformStep(op="sort", field="id", direction="desc"),
            TransformStep(op="sample", value=2),
        ),
        (TransformStep(op="aggregate", field="v", agg="sum"), TransformStep(op="sample", value=2)),
        (
            TransformStep(op="offset", value=1),
            TransformStep(op="offset", value=2),
            TransformStep(op="sample", value=3),
            TransformStep(op="sample", value=1),
        ),
    ],
    ids=["filter", "search", "ascending", "descending", "sum", "repeated-slices"],
)
def test_dask_plan_matches_ordered_execution(steps: tuple[TransformStep, ...]) -> None:
    dd = require_dask()
    import pandas as pd

    records = [{"id": i, "v": 6 - i, "name": "last" if i == 5 else "other"} for i in range(6)]
    frame = dd.from_pandas(pd.DataFrame(records), npartitions=3)
    plan = TransformPlan(steps=steps)
    assert DaskDataSource(frame).fetch_with_plan(plan) == apply_plan_in_memory(records, plan)


def test_dask_plan_rejects_incomplete_input_without_breaking_bounded_pages() -> None:
    dd = require_dask()
    import pandas as pd

    frame = dd.from_pandas(pd.DataFrame({"id": range(6)}), npartitions=3)
    src = DaskDataSource(frame, max_compute_rows=3)
    page = src.plan_for(DataQuery(offset=1, limit=2))
    assert src.fetch_with_plan(page) == [{"id": 1}, {"id": 2}]
    sample_first = TransformPlan(
        steps=(
            TransformStep(op="sample", value=3),
            TransformStep(op="sort", field="id", direction="desc"),
            TransformStep(op="sample", value=1),
        )
    )
    assert src.fetch_with_plan(sample_first) == [{"id": 2}]

    for steps in (
        (TransformStep(op="filter", field="id", value=5), TransformStep(op="sample", value=1)),
        (TransformStep(op="aggregate", field="id", agg="sum"),),
        (TransformStep(op="offset", value=2), TransformStep(op="sample", value=2)),
    ):
        with pytest.raises(HedronError, match="HED-DATA-0051"):
            src.fetch_with_plan(TransformPlan(steps=steps))


@pytest.mark.parametrize(
    "first",
    [TransformStep(op="project", field="id"), TransformStep(op="offset", value=1)],
)
def test_dask_late_sample_cannot_bypass_intermediate_budgets(first: TransformStep) -> None:
    dd = require_dask()
    import pandas as pd

    frame = dd.from_pandas(pd.DataFrame({"id": range(6)}), npartitions=2)
    plan = TransformPlan(steps=(first, TransformStep(op="sample", value=1)), max_rows=2)
    with pytest.raises(HedronError, match="max_rows"):
        DaskDataSource(frame).fetch_with_plan(plan)
