"""The injected archive list in a compaction summary stays bounded.

``archive_list_for_summary`` appends, to the committed summary, every archive the replaced rows
named that no kept row points at. Left uncapped, that list is re-read by the next compaction and
grows monotonically: one measured Telegram session listed 1 348 paths (~121 k chars, 80 % of its
last summary, ~28 % of every request's context). The list must name at most
``ARCHIVE_LIST_MAX_ENTRIES`` archives and say how many more there are.
"""

from tools.tool_result_storage import (
    ARCHIVE_LIST_HEADING,
    ARCHIVE_LIST_MAX_ENTRIES,
    archive_list_for_summary,
)


def _named(n: int) -> set[str]:
    return {f"cache/pruned/s1_20260101_000000_{i:04d}_read_file.txt" for i in range(n)}


def test_the_archive_list_names_at_most_the_cap_and_counts_the_rest():
    n = ARCHIVE_LIST_MAX_ENTRIES * 5
    block = archive_list_for_summary(_named(n), kept=[])

    assert block
    paths = [ln for ln in block.splitlines() if ln.startswith("- ") and "autres archives" not in ln]
    assert len(paths) == ARCHIVE_LIST_MAX_ENTRIES, (
        f"{len(paths)} paths listed for {n} archives: the cap is {ARCHIVE_LIST_MAX_ENTRIES}"
    )
    rest = n - ARCHIVE_LIST_MAX_ENTRIES
    assert f"+ {rest} autres archives" in block, block[-300:]


def test_the_cap_keeps_the_newest_archives_by_name():
    block = archive_list_for_summary(_named(ARCHIVE_LIST_MAX_ENTRIES + 7), kept=[])

    paths = [ln for ln in block.splitlines() if ln.startswith("- ") and "autres archives" not in ln]
    assert len(paths) == ARCHIVE_LIST_MAX_ENTRIES
    # Archive names sort chronologically: the kept window must be the tail, not the head.
    total = ARCHIVE_LIST_MAX_ENTRIES + 7
    assert f"_{total - 1:04d}_read_file" in block and "_0000_read_file" not in block


def test_a_list_within_the_cap_is_unchanged_and_has_no_counter():
    named = _named(3)
    block = archive_list_for_summary(named, kept=[])

    assert block.startswith("\n\n" + ARCHIVE_LIST_HEADING)
    assert all(ref.split("/")[-1] in block for ref in named)
    assert "autres archives" not in block
    assert len([ln for ln in block.splitlines() if ln.startswith("- ")]) == 3
