"""Explicit retained history; new migration tests stay in the default suite.

Keep files in place to preserve historical fixtures/import paths. Selection is
reported as deselection, never as a pass or an environment skip.
"""

HISTORICAL_MIGRATIONS = frozenset({
    107, 108, 109, 114, 116, 117, 120, 121, 122, 123, 124, 125,
    126, 127, 128, 129, 130, 132,
})
HISTORICAL_FILES = frozenset(f"test_upgrade_v{version}.py" for version in HISTORICAL_MIGRATIONS)
HISTORICAL_FUNCTIONS = {
    "test_cognition_layer.py": {"test_upgrade_v111_from_v110_preserves_data"},
    "test_cognition_review.py": {"test_upgrade_v112_from_v111_preserves_data"},
    "test_cleanup_b3_index.py": {
        "test_old_queued_work_terminates_despite_retry_delay",
        "test_live_old_owner_can_retire_but_others_cannot_steal",
        "test_expired_owner_cannot_finish_or_requeue",
        "test_fts_backfill_skips_old_passages_and_retirement_cleans_derived_rows",
    },
}


def is_historical(filename: str, function: str) -> bool:
    return filename in HISTORICAL_FILES or function in HISTORICAL_FUNCTIONS.get(filename, ())
