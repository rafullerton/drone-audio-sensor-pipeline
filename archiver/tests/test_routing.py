from archiver.routing import ArchiveRoute, archive_route


SOURCE_ID = 'govinbound/inbound/day/source.zip@"etag-1"'
SOURCE_SHA = "a" * 64


def _route(mode="blob_source", **overrides):
    values = {
        "origin": "gov",
        "source_alias": "gov-primary",
        "source_id": SOURCE_ID,
        "source_sha256": SOURCE_SHA,
        "blob_source_skip_enabled": True,
        "blob_source_allowlist": frozenset({"gov-primary"}),
        "discard_origins": frozenset({"sim"}),
    }
    values.update(overrides)
    return archive_route(mode, **values)


def test_blob_source_requires_every_cutover_proof():
    assert _route() is ArchiveRoute.BLOB_SOURCE
    assert _route(blob_source_skip_enabled=False) is ArchiveRoute.STREAM
    assert _route(source_alias="unknown") is ArchiveRoute.STREAM
    assert _route(source_id="mutable-name.zip") is ArchiveRoute.STREAM
    assert _route(source_sha256="not-a-digest") is ArchiveRoute.STREAM


def test_legacy_unknown_and_malformed_modes_use_universal_stream_path():
    for mode in (None, "", "stream", "STREAM", "unexpected", 2):
        assert _route(mode) is ArchiveRoute.STREAM


def test_source_identity_rejects_urls_sas_and_empty_generation():
    assert _route(source_id="https://account.blob.core/inbound/a.zip@etag") is ArchiveRoute.STREAM
    assert _route(source_id="account/inbound/a.zip?sig=secret@etag") is ArchiveRoute.STREAM
    assert _route(source_id="account/inbound/a.zip@") is ArchiveRoute.STREAM


def test_none_requires_an_explicitly_configured_discard_origin():
    assert _route("none", origin="sim") is ArchiveRoute.NONE
    assert _route("none", origin="gov") is ArchiveRoute.STREAM
