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
from openpyxl import Workbook

import migrate

PORTFOLIO = "123456789012345678"
DOI = "10.1234/example"
ORIGIN = "https://dataverse.example.invalid"


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def manifest(tmp_path, *, data_doi=DOI, source_url="http://digitalassets.lib.berkeley.edu/source"):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = migrate.SHEET
    sheet.append(["Portfolio Id", "MMS Id", "LDC Catalog number", "Added to Dataverse", migrate.STATIC_URL])
    sheet.append([PORTFOLIO, "987", "LDC1", None, source_url])
    sheet.append([])
    inventory = tmp_path / "inventory.xlsx"
    workbook.save(inventory)
    metadata = write_json(tmp_path / "records.json", {"LDC1": {
        "ldc_id": "LDC1", "portfolio_id": int(PORTFOLIO), "mmsid": 987,
        "scraped_metadata": {"doi": f"https://doi.org/{DOI.upper()}"},
        "doi_metadata": {
            "doi": data_doi, "titles": [{"title": "Example"}],
            "creators": [{"name": "Example, Pat"}], "publicationYear": 2024,
            "descriptions": [{"description": "Example description"}],
        },
    }})
    overrides = write_json(tmp_path / "overrides.json", {
        PORTFOLIO: {"restrictFiles": True, "termsOfUse": "Example terms",
                    "metadataBlocks": {"citation": {"fields": [
                        migrate.field("title", "Reviewed title"),
                    ]}}},
    })
    path = tmp_path / "manifest.json"
    assert migrate.prepare(Namespace(inventory=inventory, metadata=metadata,
                                     overrides=overrides, source_root=tmp_path, manifest=path)) == 0
    return path


def source(tmp_path):
    directory = tmp_path / "source" / "nested"
    directory.mkdir(parents=True)
    (directory / "text.txt").write_bytes(b"payload")
    return directory


def test_prepare_matches_exact_portfolio_and_applies_override(tmp_path):
    source(tmp_path)
    [item] = migrate.read_json(manifest(tmp_path))["datasets"]
    assert item["blockers"] == []
    assert item["portfolio_id"] == PORTFOLIO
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
    assert item["blockers"]
    assert item["files"] == []


@pytest.mark.parametrize("path", ["standalone.tgz", "extensionless"])
def test_prepare_flags_file_urls_for_manual_transfer(tmp_path, path):
    if path == "extensionless":
        (tmp_path / path).write_bytes(b"standalone")
    url = f"http://digitalassets.lib.berkeley.edu/{path}"
    [item] = migrate.read_json(manifest(tmp_path, source_url=url))["datasets"]
    assert item["manual_transfer"] is True
    assert item["source_path"] == path
    assert item["directory"] is None
    assert item["files"] == []
    assert "Static URL points to a file; manual transfer required" in item["blockers"]


def test_prepare_resolves_encoded_directory_url(tmp_path):
    directory = tmp_path / "dotted directory.v1"
    directory.mkdir()
    (directory / "source.txt").write_bytes(b"source")
    url = "http://digitalassets.lib.berkeley.edu/dotted%20directory.v1"
    [item] = migrate.read_json(manifest(tmp_path, source_url=url))["datasets"]
    assert item["blockers"] == []
    assert item["directory"] == directory.name
    assert item["manual_transfer"] is False


def test_prepare_blocks_doi_disagreement(tmp_path):
    source(tmp_path)
    [item] = migrate.read_json(manifest(tmp_path, data_doi="10.1234/different"))["datasets"]
    assert "DataCite DOI differs from scraped DOI" in item["blockers"]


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
        if path == "/api/access/datafile/7":
            return httpx.Response(200, content=b"payload")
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
        return Namespace(action="load", manifest=path, state=tmp_path / "state.sqlite",
                         url=ORIGIN, collection="ldc", portfolio=[PORTFOLIO], max_upload_bytes=100,
                         max_files=20, source_root=tmp_path, scratch=tmp_path, timeout=30,
                         verify_downloads=True, retry_unconfirmed=False, recover_draft_id=None,
                         report=tmp_path / "first.json")

    return build


def test_resume_after_lost_upload_response(batch, tmp_path):
    server = Staging(lose_response=True)
    args = batch(server)
    assert migrate.run_batch(args) == 1
    args.report = tmp_path / "resumed.json"
    assert migrate.run_batch(args) == 0
    assert server.uploads == 1
    [item] = migrate.read_json(args.report)["datasets"]
    assert item["files"][0]["status"] == "verified"
    with sqlite3.connect(args.state) as database:
        assert database.execute("SELECT status FROM files").fetchone() == ("verified",)


def test_draft_creation_recovery_requires_explicit_match(batch, tmp_path):
    server = Staging(lose_import=True)
    args = batch(server)
    assert migrate.run_batch(args) == 1
    assert server.uploads == 0
    args.report = tmp_path / "recovered.json"
    args.recover_draft_id = 42
    assert migrate.run_batch(args) == 0
    assert server.uploads == 1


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
    assert migrate.run_batch(args) == 1
    [item] = migrate.read_json(args.report)["datasets"]
    assert item["files"][0]["status"] == "conflict"
