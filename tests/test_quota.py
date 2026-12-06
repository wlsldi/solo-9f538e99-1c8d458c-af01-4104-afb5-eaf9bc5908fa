"""Byte-quota behaviour for prewarm.

Covers the new cap described in the panel requirements:

* quota usage is the UTF-8 byte sum of Redis paths that are still valid and
  whose last writer was prewarm; earlier rounds count too;
* manual rewrite / invalidate / natural expiry free quota immediately;
* a tile that does not fit at its own write moment is recorded as
  ``quota_exceeded`` and the run keeps processing later tiles;
* usage already above the cap never deletes or rewrites existing cache;
* quota freed *while a run is in progress* lets later tiles recover;
* the panel saves the cap and the prewarm form can carry it per run.

All tests run against a disposable real Redis (see conftest.py).
"""

from __future__ import annotations

import threading
import time
from urllib.parse import urlparse

import pytest

from app.prewarm import run_prewarm, start_background_prewarm
from app.snapshot import Snapshot, SnapshotTile
from app.store import TileStore, utf8_byte_len


@pytest.fixture()
def store(redis_server, rclient):
    return TileStore(rclient, snapshot_id="snap-quota")


def _tile(tile_id: str, expiry: int, path: str | None = None) -> SnapshotTile:
    return SnapshotTile(
        tile_id=tile_id,
        source_path=path or f"/tiles/v2/{tile_id}.png",
        original_expiry=expiry,
    )


def _snapshot(*tiles: SnapshotTile, snapshot_id: str = "snap-quota") -> Snapshot:
    return Snapshot(
        snapshot_id=snapshot_id,
        snapshot_at=int(time.time()) - 3600,
        source_cluster="test",
        tiles=tuple(tiles),
    )


def _wait_run(store: TileStore, run_id: str, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = store.get_run(run_id)
        if run and run["status"] != "running":
            return run
        time.sleep(0.01)
    raise AssertionError(f"run {run_id} did not finish")


def _run_id_from_location(location: str) -> str:
    return urlparse(location).path.rsplit("/", 1)[-1]


# ---------------------------------------------------------------------------
# Accounting
# ---------------------------------------------------------------------------


def test_quota_usage_counts_only_valid_prewarm_paths(store):
    now = int(time.time())
    p1 = "/tiles/v2/10/1/1.png"
    p2 = "/tiles/v2/10/1/2.webp"
    assert store.prewarm_tile(_tile("10/1/1", now + 3600, p1), now).status == "recovered"
    assert store.prewarm_tile(_tile("10/1/2", now + 3600, p2), now).status == "recovered"

    usage = store.quota_usage()
    assert usage.entry_count == 2
    assert usage.used_bytes == utf8_byte_len(p1) + utf8_byte_len(p2)

    # Manual rewrite: last_action becomes 'write' and the value changes, so
    # the old prewarm path stops counting and its bytes are freed at once.
    store.write_tile("10/1/1", "/manual/daily-write-path.png", 600, now)
    usage = store.quota_usage()
    assert usage.entry_count == 1
    assert usage.used_bytes == utf8_byte_len(p2)

    # Invalidate removes the key and marks last_action=invalidate.
    assert store.invalidate_tile("10/1/2", now) is True
    usage = store.quota_usage()
    assert usage.entry_count == 0
    assert usage.used_bytes == 0

    # Natural expiry / eviction of a prewarm entry drops it from the sum.
    store.prewarm_tile(_tile("10/1/3", now + 1), now)
    assert store.quota_usage().entry_count == 1
    store.client.delete(store.tile_key("10/1/3"))
    usage = store.quota_usage()
    assert usage.entry_count == 0
    assert usage.used_bytes == 0


def test_quota_counts_utf8_bytes_not_characters(store):
    now = int(time.time())
    # Three CJK characters: 3 UTF-8 bytes each, while len(str) counts 1.
    path = "/瓦片/示例.png"
    expected = utf8_byte_len(path)
    assert expected > len(path)
    outcome = store.prewarm_tile(
        _tile("12/1/1", now + 3600, path), now, byte_limit=expected
    )
    assert outcome.status == "recovered"
    assert outcome.path_bytes == expected
    assert outcome.quota_used == expected
    assert store.quota_usage().used_bytes == expected

    # A cap one byte below the path must reject it with byte-exact numbers.
    other = "/瓦片/示例2.png"
    blocked = store.prewarm_tile(
        _tile("12/1/2", now + 3600, other), now, byte_limit=expected - 1
    )
    # Note the second path has one extra ASCII char ('2'), so its own size
    # is expected+1; either way it cannot fit under expected-1.
    assert blocked.status == "quota_exceeded"
    assert blocked.quota_needed == utf8_byte_len(other)
    assert blocked.quota_limit == expected - 1
    assert store.client.exists(store.tile_key("12/1/2")) == 0


def test_quota_config_persists_and_defaults_unlimited(store):
    assert store.get_quota_config()["byte_limit"] is None
    now = int(time.time())
    store.set_quota_limit(1234, now)
    assert store.get_quota_config() == {"byte_limit": 1234, "updated_at": now}
    store.set_quota_limit(None, now + 1)
    assert store.get_quota_config()["byte_limit"] is None


# ---------------------------------------------------------------------------
# Cap enforcement in runs
# ---------------------------------------------------------------------------


def test_cap_records_quota_exceeded_and_continues(store):
    now = int(time.time())
    paths = ["/t/0001.png", "/t/0002.png", "/t/0003.png", "/t/0004.png"]
    sizes = [utf8_byte_len(p) for p in paths]
    tiles = [_tile(f"10/4/{i}", now + 3600, p) for i, p in enumerate(paths)]
    cap = sizes[0] + sizes[1]  # exactly the first two paths

    run_id = run_prewarm(store, _snapshot(*tiles), clock=lambda: now, byte_limit=cap)
    run = _wait_run(store, run_id)

    assert run["status"] == "completed"
    assert run["byte_limit"] == cap
    assert run["recovered"] == 2
    assert run["quota"] == 2
    assert run["skipped"] == 2
    assert [item["status"] for item in run["items"]] == [
        "recovered",
        "recovered",
        "quota_exceeded",
        "quota_exceeded",
    ]
    third = run["items"][2]
    assert third["path_bytes"] == sizes[2]
    assert third["quota_used"] == cap
    assert third["quota_needed"] == sizes[2]
    assert third["quota_limit"] == cap
    assert "额度不足" in third["detail"]

    assert store.client.exists(store.tile_key("10/4/0")) == 1
    assert store.client.exists(store.tile_key("10/4/1")) == 1
    assert store.client.exists(store.tile_key("10/4/2")) == 0
    assert store.client.exists(store.tile_key("10/4/3")) == 0
    usage = store.quota_usage()
    assert usage.used_bytes == cap
    assert usage.entry_count == 2


def test_zero_cap_blocks_every_new_write_but_keeps_cache(store):
    now = int(time.time())
    tiles = [_tile("10/8/1", now + 3600, "/z/one.png")]
    run_id = run_prewarm(store, _snapshot(*tiles), clock=lambda: now, byte_limit=0)
    run = _wait_run(store, run_id)
    assert run["status"] == "completed"
    assert run["quota"] == 1
    assert run["items"][0]["status"] == "quota_exceeded"
    assert store.client.exists(store.tile_key("10/8/1")) == 0


def test_usage_above_cap_keeps_existing_cache_and_protections(store, rclient):
    now = int(time.time())
    paths = ["/keep/a.png", "/keep/b.png", "/keep/c.png"]
    tiles = [
        _tile(f"10/5/{i}", now + 3600 + i * 100, path)
        for i, path in enumerate(paths)
    ]
    first_id = run_prewarm(store, _snapshot(*tiles), clock=lambda: now)
    first = _wait_run(store, first_id)
    assert first["recovered"] == 3
    total_bytes = sum(utf8_byte_len(p) for p in paths)

    # Cap far below the occupancy left by earlier rounds, plus one new tile.
    extra = _tile("10/5/9", now + 3600, "/keep/d-new.png")
    snapshot2 = _snapshot(*tiles, extra, snapshot_id="snap-quota2")
    retry_id = run_prewarm(
        store, snapshot2, clock=lambda: now + 10, byte_limit=10
    )
    retry = _wait_run(store, retry_id)
    statuses = {item["tile_id"]: item["status"] for item in retry["items"]}

    # Existing keys hit the present guard before the quota gate: they stay.
    for i in range(3):
        assert statuses[f"10/5/{i}"] == "already_present"
    # The missing new tile is gated because live usage is already over cap.
    assert statuses["10/5/9"] == "quota_exceeded"

    # Original cache values and the original expiry anchor are untouched.
    for i, path in enumerate(paths):
        assert rclient.get(store.tile_key(f"10/5/{i}")) == path
    assert int(rclient.hget(store.meta_key("10/5/0"), "expires_at")) == now + 3600
    assert rclient.exists(store.tile_key("10/5/9")) == 0

    usage = store.quota_usage()
    assert usage.used_bytes == total_bytes
    assert total_bytes > 10


def test_quota_freed_mid_run_allows_later_tiles_to_fill(store):
    """Headline self-test: block on cap, free one entry mid-run, then fill."""
    now = int(time.time())
    # Every path has the same UTF-8 length L, so cap = 2L admits exactly two.
    paths = [f"/q/{i:04d}.png" for i in range(5)]
    lengths = [utf8_byte_len(p) for p in paths]
    assert len(set(lengths)) == 1
    length = lengths[0]
    cap = 2 * length
    tiles = [_tile(f"10/6/{i}", now + 3600, path) for i, path in enumerate(paths)]
    snapshot = _snapshot(*tiles)

    run_id, worker = start_background_prewarm(
        store, snapshot, sleep_seconds=0.2, byte_limit=cap
    )

    freed = threading.Event()

    def watcher() -> None:
        deadline = time.time() + 15
        while time.time() < deadline:
            run = store.get_run(run_id)
            statuses = [item["status"] for item in (run or {}).get("items", [])]
            if "quota_exceeded" in statuses and not freed.is_set():
                # Free the first recovered entry while the run is still going.
                store.invalidate_tile("10/6/0", int(time.time()))
                freed.set()
                return
            time.sleep(0.01)

    watcher_thread = threading.Thread(target=watcher, name="quota-free-watcher", daemon=True)
    watcher_thread.start()

    run = _wait_run(store, run_id, timeout=25)
    worker.join(timeout=5)
    watcher_thread.join(timeout=5)

    assert freed.is_set(), "watcher never observed a quota_exceeded item"
    assert [item["status"] for item in run["items"]] == [
        "recovered",       # 10/6/0 written, then invalidated by the watcher
        "recovered",       # 10/6/1 written
        "quota_exceeded",  # 10/6/2 blocked at 2L occupancy
        "recovered",       # 10/6/3 fits after 10/6/0's L bytes are freed
        "quota_exceeded",  # 10/6/4 blocked again at 2L
    ]

    # The invalidated entry keeps its touched protection and stays empty.
    assert store.client.exists(store.tile_key("10/6/0")) == 0
    meta0 = store.client.hgetall(store.meta_key("10/6/0"))
    assert meta0.get("last_action") == "invalidate"
    assert meta0.get("touched") == "1"

    # The supplemental fill after the free actually landed with its path.
    assert store.client.get(store.tile_key("10/6/3")) == paths[3]

    # Live quota now counts only the two prewarm entries still valid.
    usage = store.quota_usage()
    assert usage.entry_count == 2
    assert usage.used_bytes == 2 * length


def test_natural_expiry_frees_quota_and_later_tile_fits(store):
    now = int(time.time())
    first = _tile("10/7/1", now + 1, "/q/early.png")
    assert store.prewarm_tile(first, now, byte_limit=utf8_byte_len("/q/early.png")).status == "recovered"
    assert store.quota_usage().entry_count == 1

    # Wait for the original (short) expiry; the next quota judgment's GET
    # triggers Redis lazy expiry and the bytes are counted as freed.
    time.sleep(1.3)
    assert store.quota_usage().used_bytes == 0

    second = _tile("10/7/2", int(time.time()) + 3600, "/q/later.png")
    outcome = store.prewarm_tile(
        second, int(time.time()), byte_limit=utf8_byte_len("/q/later.png")
    )
    assert outcome.status == "recovered"


# ---------------------------------------------------------------------------
# HTTP / panel
# ---------------------------------------------------------------------------


def test_panel_renders_quota_card_and_saved_limit(client):
    page = client.get("/").get_data(as_text=True)
    assert "预热路径字节额度" in page
    assert 'name="byte_limit"' in page
    assert "UTF-8 字节" in page

    resp = client.post("/quota/limit", data={"byte_limit": "2048"}, follow_redirects=True)
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "已保存预热路径字节上限 2,048 字节" in body

    page = client.get("/").get_data(as_text=True)
    assert 'value="2048"' in page
    store = client.application.extensions["tile_store"]
    assert store.get_quota_config()["byte_limit"] == 2048


@pytest.mark.parametrize("bad", ["abc", "-1", "1.5", "9" * 13, "+12"])
def test_quota_limit_validation_rejects_bad_values(client, bad):
    resp = client.post("/quota/limit", data={"byte_limit": bad}, follow_redirects=True)
    body = resp.get_data(as_text=True)
    assert "字节上限保存失败" in body
    store = client.application.extensions["tile_store"]
    assert store.get_quota_config()["byte_limit"] is None


def test_blank_quota_limit_clears_cap(client):
    client.post("/quota/limit", data={"byte_limit": "100"})
    resp = client.post("/quota/limit", data={"byte_limit": ""}, follow_redirects=True)
    assert "已清除预热路径字节上限" in resp.get_data(as_text=True)
    store = client.application.extensions["tile_store"]
    assert store.get_quota_config()["byte_limit"] is None


def test_prewarm_form_cap_end_to_end_with_panel_usage(app, client):
    store = app.extensions["tile_store"]
    # The bundled test snapshot's active paths are all 20 UTF-8 bytes.
    resp = client.post("/prewarm", data={"byte_limit": "45"}, follow_redirects=False)
    assert resp.status_code == 302
    run_id = _run_id_from_location(resp.headers["Location"])
    run = _wait_run(store, run_id)

    assert run["byte_limit"] == 45
    assert run["recovered"] == 2  # 10/1/1 and 10/1/3 (40 bytes total)
    assert run["expired"] == 1     # 10/1/2
    assert run["quota"] == 1       # 10/1/4 needs 20 -> 60 > 45
    statuses = {item["tile_id"]: item["status"] for item in run["items"]}
    assert statuses["10/1/4"] == "quota_exceeded"

    detail = client.get(f"/runs/{run_id}").get_data(as_text=True)
    assert "额度不足，跳过" in detail
    assert "额度不足跳过" in detail
    assert "路径字节" in detail

    page = client.get("/").get_data(as_text=True)
    assert "预热路径字节额度" in page
    assert "40 字节" in page  # two surviving prewarm paths × 20 bytes
    # The cap typed into the prewarm form is remembered as the panel cap.
    assert store.get_quota_config()["byte_limit"] == 45


def test_prewarm_without_cap_field_uses_saved_limit(app, client):
    store = app.extensions["tile_store"]
    client.post("/quota/limit", data={"byte_limit": "45"})

    resp = client.post("/prewarm")  # no byte_limit field at all
    assert resp.status_code == 302
    run_id = _run_id_from_location(resp.headers["Location"])
    run = _wait_run(store, run_id)
    assert run["byte_limit"] == 45
    assert run["recovered"] == 2
    assert run["quota"] == 1


def test_prewarm_accepts_quota_bytes_alias(app, client):
    store = app.extensions["tile_store"]
    resp = client.post("/prewarm", data={"quota_bytes": "45"})
    assert resp.status_code == 302
    run_id = _run_id_from_location(resp.headers["Location"])
    run = _wait_run(store, run_id)
    assert run["byte_limit"] == 45
    assert run["quota"] == 1
    assert store.get_quota_config()["byte_limit"] == 45


def test_panel_usage_drops_after_page_invalidate(app, client):
    store = app.extensions["tile_store"]
    resp = client.post("/prewarm", data={"byte_limit": "1000"})
    run_id = _run_id_from_location(resp.headers["Location"])
    _wait_run(store, run_id)
    assert store.quota_usage().used_bytes == 60  # three active paths × 20

    client.post("/tiles/10/1/1/invalidate")
    usage = store.quota_usage()
    assert usage.used_bytes == 40
    assert usage.entry_count == 2
    page = client.get("/").get_data(as_text=True)
    assert "40 字节" in page
