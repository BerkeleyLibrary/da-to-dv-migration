"""Regression coverage for the draft migration CLI."""
import hashlib
import io
import json
import sqlite3
from argparse import Namespace
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest

import migrate

LDC = "LDC1"
DOI = "10.1234/example"
ORIGIN = "https://dataverse.example.invalid"


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def manifest(tmp_path, *, terms=True, data_doi=DOI, source_url="http://digitalassets.lib.berkeley.edu/source"):
    metadata = write_json(tmp_path / "records.json", {LDC: {
        "ldc_id": LDC,
        "digital_assets_link": source_url,
        "scraped_metadata": {"doi": f"https://doi.org/{DOI.upper()}"},
        "doi_metadata": {
            "doi": data_doi, "titles": [{"title": "Example"}],
            "creators": [{"name": "Example, Pat"}], "publicationYear": 2024,
            "descriptions": [{"description": "Example description"}],
        },
    }})
    overrides = write_json(tmp_path / "overrides.json", {
        LDC: {"restrictFiles": True, **({"termsOfUse": "Example terms"} if terms else {}),
                    "metadataBlocks": {"citation": {"fields": [
                        migrate.field("title", "Reviewed title"),
                    ]}}},
    })
    path = tmp_path / "manifest.json"
    assert migrate.prepare(Namespace(metadata=metadata,
                                     overrides=overrides, source_root=tmp_path, manifest=path)) == 0
    return path


def source(tmp_path):
    directory = tmp_path / "source" / "nested"
    directory.mkdir(parents=True)
    (directory / "text.txt").write_bytes(b"payload")
    return directory


def test_prepare_preserves_ldc_catalog_number_and_applies_override(tmp_path):
    source(tmp_path)
    [item] = migrate.read_json(manifest(tmp_path))["datasets"]
    assert item["draft_blockers"] == item["file_blockers"] == []
    assert item["ldc_id"] == LDC
    assert item["doi"] == DOI
    fields = item["payload"]["datasetVersion"]["metadataBlocks"]["citation"]["fields"]
    assert {field["typeName"]: field["value"] for field in fields}["title"] == "Reviewed title"
    [entry] = item["files"]
    assert entry["path"] == "nested/text.txt"
    assert entry["checksums"]["SHA-256"] == hashlib.sha256(b"payload").hexdigest()


@pytest.mark.parametrize("directory", ["../outside", "%2e%2e/outside", "missing", "linked"])
def test_prepare_blocks_unsafe_or_missing_sources(tmp_path, directory):
    source(tmp_path)
    (tmp_path / "linked").symlink_to(tmp_path / "source", target_is_directory=True)
    [item] = migrate.read_json(manifest(tmp_path, source_url=f"http://digitalassets.lib.berkeley.edu/{directory}"))["datasets"]
    assert item["file_blockers"]
    assert item["files"] == []


@pytest.mark.parametrize("path", ["standalone.tgz", "landing.html", "extensionless"])
def test_prepare_flags_file_urls_for_manual_transfer(tmp_path, path):
    if path == "extensionless":
        (tmp_path / path).write_bytes(b"standalone")
    url = f"http://digitalassets.lib.berkeley.edu/{path}"
    [item] = migrate.read_json(manifest(tmp_path, source_url=url))["datasets"]
    assert item["manual_transfer"] is True
    assert item["source_path"] == path
    assert item["directory"] is None
    assert item["files"] == []
    assert "DA URL points to a file; manual transfer required" in item["file_blockers"]


def test_prepare_resolves_encoded_directory_url(tmp_path):
    directory = tmp_path / "dotted directory.v1"
    directory.mkdir()
    (directory / "source.txt").write_bytes(b"source")
    url = "http://digitalassets.lib.berkeley.edu/dotted%20directory.v1"
    [item] = migrate.read_json(manifest(tmp_path, source_url=url))["datasets"]
    assert item["draft_blockers"] == item["file_blockers"] == []
    assert item["directory"] == directory.name
    assert item["manual_transfer"] is False


def test_prepare_blocks_doi_disagreement(tmp_path):
    source(tmp_path)
    [item] = migrate.read_json(manifest(tmp_path, data_doi="10.1234/different"))["datasets"]
    assert "DataCite DOI differs from scraped DOI" in item["draft_blockers"]


def test_outer_zip_preserves_original_file(tmp_path):
    original = io.BytesIO()
    with ZipFile(original, "w") as archive:
        archive.writestr("payload.txt", "hello")
    original.seek(0)
    with migrate.upload_stream(original, Path("nested/archive.zip"), tmp_path) as (path, stream):
        assert path == Path("nested/archive.zip.zip")
        with ZipFile(stream) as archive:
            assert archive.namelist() == ["archive.zip"]
            assert archive.read("archive.zip") == original.getvalue()


class Staging:
    """Model the API endpoints used by the CLI without contacting Dataverse."""

    def __init__(self, *, draft=False, lose_response=False, lose_import=False):
        self.draft = draft
        self.lose_response = lose_response
        self.lose_import = lose_import
        self.uploads = 0
        self.entries = []

    def __call__(self, request):
        path = request.url.path
        if path == "/api/datasets/:persistentId":
            assert request.url.params["persistentId"] == f"doi:{DOI}"
            if not self.draft:
                return httpx.Response(404)
            return self.ok({"id": 42, "latestVersion": {"versionState": "DRAFT"}})
        if path == "/api/dataverses/ldc/validateDatasetJson":
            assert "datasetVersion" in json.loads(request.read())
            return self.ok({})
        if path == "/api/dataverses/ldc/datasets/:import":
            assert request.url.params["release"] == "no"
            assert request.headers["X-Dataverse-key"] == "fake-import-token"
            self.draft = True
            if self.lose_import:
                raise httpx.ReadTimeout("lost import response")
            return self.ok({"id": 42})
        if path == "/api/dataverses/ldc/contents":
            return self.ok([{"id": 42, "type": "dataset"}])
        if path == "/api/datasets/42/versions/:draft/files":
            assert request.method == "GET"
            return self.ok(self.entries, totalCount=len(self.entries))
        if path == "/api/datasets/42/add":
            self.uploads += 1
            body = request.read()
            assert b'"tabIngest": false' in body
            assert b'"directoryLabel": "nested"' in body
            assert b'payload' in body
            assert request.headers["X-Dataverse-key"] == "fake-upload-token"
            entry = {"directoryLabel": "nested", "restricted": True, "dataFile": {
                "id": 7, "filename": "text.txt", "filesize": len(b"payload"),
                "checksum": {"type": "SHA-256", "value": hashlib.sha256(b"payload").hexdigest()},
            }}
            self.entries.append(entry)
            if self.lose_response:
                raise httpx.ReadTimeout("lost response")
            return self.ok({"files": [entry]})
        raise AssertionError(f"Unexpected path {path}")

    @staticmethod
    def ok(data, **extra):
        return httpx.Response(200, json={"status": "OK", "data": data, **extra})


@pytest.fixture
def batch(tmp_path, monkeypatch):
    source(tmp_path)
    path = manifest(tmp_path)
    monkeypatch.setenv("DATAVERSE_TOKEN", "fake-upload-token")
    monkeypatch.setenv("DATAVERSE_IMPORT_TOKEN", "fake-import-token")
    client = httpx.Client

    def build(server):
        monkeypatch.setattr(migrate.httpx, "Client",
                            lambda **kwargs: client(transport=httpx.MockTransport(server), **kwargs))
        return Namespace(action="create-drafts", manifest=path, state=tmp_path / "state.sqlite",
                         url=ORIGIN, collection="ldc", ldc=[LDC], max_upload_bytes=100,
                         max_files=20, source_root=tmp_path, scratch=tmp_path, timeout=30,
                         retry_unconfirmed=False, recover_draft_id=None,
                         report=tmp_path / "first.json")

    return build


def test_resume_after_lost_upload_response(batch, tmp_path):
    server = Staging(lose_response=True)
    args = batch(server)
    assert migrate.run_batch(args) == 0
    args.action = "load-files"
    args.report = tmp_path / "upload.json"
    assert migrate.run_batch(args) == 1
    args.report = tmp_path / "resumed.json"
    assert migrate.run_batch(args) == 0
    assert server.uploads == 1
    [item] = migrate.read_json(args.report)["datasets"]
    assert item["files"][0]["status"] == "matched"
    with sqlite3.connect(args.state) as database:
        assert database.execute("SELECT status FROM files").fetchone() == ("matched",)


def test_draft_creation_recovery_requires_explicit_match(batch, tmp_path):
    server = Staging(lose_import=True)
    args = batch(server)
    assert migrate.run_batch(args) == 1
    assert server.uploads == 0
    args.report = tmp_path / "recovered.json"
    args.recover_draft_id = 42
    assert migrate.run_batch(args) == 0
    assert server.uploads == 0


def test_untracked_doi_collision_is_reported(batch):
    server = Staging(draft=True)
    args = batch(server)
    assert migrate.run_batch(args) == 1
    [item] = migrate.read_json(args.report)["datasets"]
    assert "DOI already exists" in item["error"]
    assert server.uploads == 0


def test_oversize_handoff_and_reconciliation(batch, tmp_path):
    server = Staging()
    args = batch(server)
    args.max_upload_bytes = 1
    assert migrate.run_batch(args) == 0
    args.action = "load-files"
    args.report = tmp_path / "load.json"
    assert migrate.run_batch(args) == 1
    assert server.uploads == 0
    [item] = migrate.read_json(args.report)["datasets"]
    assert item["files"][0]["status"] == "administrator-transfer-required"
    assert item["files"][0]["sha256"] == hashlib.sha256(b"payload").hexdigest()

    args.action = "reconcile"
    args.report = tmp_path / "reconciled.json"
    server.entries = [{"directoryLabel": "nested", "restricted": True, "dataFile": {
        "id": 7, "filename": "text.txt", "filesize": len(b"payload"),
        "checksum": {"type": "SHA-256", "value": "wrong-checksum"},
    }}]
    assert migrate.run_batch(args) == 0
    [item] = migrate.read_json(args.report)["datasets"]
    assert item["files"][0]["status"] == "matched"

    server.entries[0]["dataFile"]["filesize"] += 1
    args.report = tmp_path / "size-mismatch.json"
    assert migrate.run_batch(args) == 1
    [item] = migrate.read_json(args.report)["datasets"]
    assert item["files"][0]["status"] == "conflict"

def test_create_draft_with_manual_transfer_blocker(batch, tmp_path, monkeypatch):
    server = Staging()
    args = batch(server)
    monkeypatch.delenv("DATAVERSE_TOKEN")
    data = migrate.read_json(args.manifest)
    [dataset] = data["datasets"]
    dataset.update(directory=None, files=[], manual_transfer=True,
                   file_blockers=["DA URL points to a file; manual transfer required"])
    write_json(args.manifest, data)

    assert migrate.run_batch(args) == 0
    [item] = migrate.read_json(args.report)["datasets"]
    assert item["draft_id"] == 42
    assert item["file_blockers"]
    assert server.uploads == 0

    # A refreshed inventory can be used once the file plan is resolved.
    dataset.update(directory="source", manual_transfer=False, file_blockers=[],
                   files=list(migrate.source_entries(tmp_path, Path("source"))))
    write_json(args.manifest, data)
    monkeypatch.setenv("DATAVERSE_TOKEN", "fake-upload-token")
    monkeypatch.delenv("DATAVERSE_IMPORT_TOKEN")
    args.action = "load-files"
    args.report = tmp_path / "load.json"
    assert migrate.run_batch(args) == 0
    assert server.uploads == 1

    dataset["files"][0]["size"] += 1
    write_json(args.manifest, data)
    args.report = tmp_path / "changed.json"
    assert migrate.run_batch(args) == 1
    [item] = migrate.read_json(args.report)["datasets"]
    assert "File inventory differs" in item["error"]
    assert server.uploads == 1


def test_load_preserves_existing_legacy_checkpoint(batch, tmp_path, monkeypatch):
    server = Staging(draft=True)
    args = batch(server)
    data = migrate.read_json(args.manifest)
    [dataset] = data["datasets"]
    dataset["blockers"] = dataset.pop("draft_blockers") + dataset.pop("file_blockers")
    dataset["portfolio_id"] = "123456789012345678"
    data["version"] = 1
    write_json(args.manifest, data)
    with sqlite3.connect(args.state) as database:
        database.execute("CREATE TABLE drafts (origin TEXT, collection TEXT, doi TEXT, "
                         "id INTEGER, fingerprint TEXT, PRIMARY KEY (origin, collection, doi))")
        legacy = hashlib.sha256(json.dumps(dataset, sort_keys=True).encode()).hexdigest()
        database.execute("INSERT INTO drafts VALUES (?, ?, ?, ?, ?)", (ORIGIN, "ldc", DOI, 42, legacy))

    monkeypatch.delenv("DATAVERSE_IMPORT_TOKEN")
    args.action = "load-files"
    assert migrate.run_batch(args) == 0
    assert server.uploads == 1


def test_load_requires_a_checkpointed_draft(batch, tmp_path):
    server = Staging()
    args = batch(server)
    assert migrate.run_batch(args) == 0
    with sqlite3.connect(args.state) as database:
        database.execute("DELETE FROM drafts")
    args.action = "load-files"
    args.report = tmp_path / "no-draft.json"
    assert migrate.run_batch(args) == 1
    [item] = migrate.read_json(args.report)["datasets"]
    assert "Create and checkpoint the draft" in item["error"]
    assert server.uploads == 0


def test_prior_metadata_checkpoint_can_resume_with_ldc_selection(batch, tmp_path):
    server = Staging()
    args = batch(server)
    assert migrate.run_batch(args) == 0
    data = migrate.read_json(args.manifest)
    [dataset] = data["datasets"]
    dataset["portfolio_id"] = "123456789012345678"
    write_json(args.manifest, data)
    old_metadata = migrate.fingerprint(
        {key: dataset[key] for key in ("portfolio_id", "ldc_id", "doi", "payload")}
    )
    with sqlite3.connect(args.state) as database:
        database.execute("UPDATE drafts SET metadata_fingerprint=?", (old_metadata,))

    args.action = "reconcile"
    args.report = tmp_path / "legacy-reconcile.json"
    assert migrate.run_batch(args) == 1  # The draft has no attached files yet.
    [result] = migrate.read_json(args.report)["datasets"]
    assert result["ldc_id"] == LDC
    assert result["files"][0]["status"] == "missing"

    del dataset["portfolio_id"]
    write_json(args.manifest, data)
    args.action = "load-files"
    args.report = tmp_path / "load.json"
    assert migrate.run_batch(args) == 0
    assert server.uploads == 1

def test_create_draft_with_terms_pending_review(batch, tmp_path):
    args = batch(Staging())
    directory = tmp_path / "optional-terms"
    directory.mkdir()
    args.manifest = manifest(directory, terms=False)
    [dataset] = migrate.read_json(args.manifest)["datasets"]
    assert dataset["draft_blockers"] == []
    assert "termsOfUse" not in dataset["payload"]["datasetVersion"]
    assert "license" not in dataset["payload"]["datasetVersion"]
    assert migrate.run_batch(args) == 0
    [result] = migrate.read_json(args.report)["datasets"]
    assert result["draft_id"] == 42
    assert result["terms_pending_review"] is True
    assert result["actual_license"] is None
