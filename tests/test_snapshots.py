from src.operations.snapshots import SnapshotStore


def test_snapshots_keep_the_latest_and_those_in_use(tmp_path):
    store = SnapshotStore(tmp_path)
    first = store.create('Test')
    store.complete(first)
    second = store.create('Test')
    store.complete(second)
    assert first.path.exists()  # still referenced by its creator

    store.release(first)
    assert not first.path.exists()
    store.release(second)
    assert second.path.exists() and store.latest() is second  # the latest is kept

    broken = store.create('Test')
    store.release(broken)  # never completed
    assert not broken.path.exists()


def test_incomplete_snapshots_are_removed_on_load(tmp_path):
    store = SnapshotStore(tmp_path)
    done = store.create('Test')
    store.complete(done)
    store.create('Test')  # a copy cut off by a crash

    reloaded = SnapshotStore(tmp_path)
    assert [s.path for s in reloaded.snapshots] == [done.path]
    assert [p for p in tmp_path.iterdir()] == [done.path]
