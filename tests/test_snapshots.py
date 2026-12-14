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


def test_a_new_snapshot_is_marked_for_upload_before_it_is_complete(tmp_path):
    store = SnapshotStore(tmp_path)
    marked_when_completed = []
    complete = store.complete
    store.complete = lambda s: (marked_when_completed.append(s.pending_upload), complete(s))

    with store.new('Test', pending_upload=True) as snapshot:
        (snapshot.path / 'level.dat').write_text('x')
    assert marked_when_completed == [True]
    assert store.pending_uploads() == [snapshot]


def test_a_failed_new_snapshot_is_deleted(tmp_path):
    store = SnapshotStore(tmp_path)
    try:
        with store.new('Test', pending_upload=True) as snapshot:
            raise OSError('disk full')
    except OSError:
        pass
    assert not snapshot.path.exists() and store.snapshots == []


def test_using_releases_the_reference(tmp_path):
    store = SnapshotStore(tmp_path)
    with store.new('Test') as first:
        pass
    with store.new('Test') as second:
        pass
    with store.using(first):
        assert first.path.exists()
    assert not first.path.exists()  # released, and not the latest
    store.release(second)
