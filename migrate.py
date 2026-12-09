"""Prepare, load, and reconcile Digital Assets datasets in Dataverse."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Iterator
from urllib.parse import unquote, urlsplit
from zipfile import ZIP_STORED, ZipFile

import httpx
from openpyxl import load_workbook

CHUNK = 1024 * 1024
SHEET = "Copy of Original Sheet1"
STATIC_URL = "Portfolio Static URL (override)"
DA_HOST = "digitalassets.lib.berkeley.edu"
DA_ROOT = Path("/srv/da")
CHECKSUMS = {"MD5": "md5", "SHA-1": "sha1", "SHA-256": "sha256", "SHA-512": "sha512"}
DATASET = "/api/datasets/:persistentId"
Json = dict[str, Any]


class MigrationError(Exception):
    """A recoverable migration problem with a diagnostic safe to display."""


def read_json(path: Path) -> Any:
    """Read an operator input or generated JSON artifact."""
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    """Publish a complete report atomically with private permissions."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as output:
        json.dump(value, output, indent=2, ensure_ascii=False)
        output.write("\n")
        output.flush()
        # Link before the temporary name is removed and preserve existing reports.
        os.link(output.name, path)


def doi(value: Any) -> str:
    """Return a canonical DOI string for matching."""
    return re.sub(r"^(https?://(?:dx\.)?doi\.org/|doi:\s*)", "", str(value or "").strip(),
                  flags=re.IGNORECASE).lower()


def field(name: str, value: Any, kind: str = "primitive", multiple: bool = False) -> Json:
    """Build a native Dataverse metadata field."""
    return {"typeName": name, "typeClass": kind, "multiple": multiple, "value": value}


def dataset_json(record: Json, override: Json) -> Json:
    """Map DataCite citation metadata and apply reviewed native field overrides."""
    citation = record["doi_metadata"] or {}
    titles = [item["title"] for item in citation.get("titles", []) if item.get("title")]
    authors = []
    for creator in citation.get("creators", []):
        if creator.get("name"):
            authors.append({"authorName": field("authorName", creator["name"])})
    descriptions = [
        {"dsDescriptionValue": field("dsDescriptionValue", item["description"])}
        for item in citation.get("descriptions", []) if item.get("description")
    ]
    identifiers = [
        {"otherIdAgency": field("otherIdAgency", "Linguistic Data Consortium"),
         "otherIdValue": field("otherIdValue", record["ldc_id"])}
    ]
    fields = [field("otherId", identifiers, "compound", True)]
    if titles:
        fields.append(field("title", titles[0]))
    if authors:
        fields.append(field("author", authors, "compound", True))
    if descriptions:
        fields.append(field("dsDescription", descriptions, "compound", True))
    if citation.get("publicationYear"):
        fields.append(field("productionDate", str(citation["publicationYear"])))

    blocks = {"citation": {"fields": fields}}
    for block, additions in override.get("metadataBlocks", {}).items():
        current = blocks.setdefault(block, {"fields": []})
        merged = {item["typeName"]: item for item in current["fields"]}
        merged.update({item["typeName"]: item for item in additions["fields"]})
        current["fields"] = list(merged.values())
    terms = {key: override[key] for key in ("license", "termsOfUse", "termsOfAccess",
                                           "fileAccessRequest") if key in override}
    return {"datasetVersion": {"metadataBlocks": blocks, **terms}}


def inventory(path: Path) -> dict[str, list[Json]]:
    """Index inventory rows by their textual Portfolio IDs."""
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook[SHEET]
        headers = next(sheet.values, ())
        columns = {name: headers.index(name) for name in
                   ("Portfolio Id", "MMS Id", "LDC Catalog number", "Added to Dataverse", STATIC_URL)}
        indexed: dict[str, list[Json]] = {}
        for row in sheet.iter_rows(min_row=2, max_col=max(columns.values()) + 1, values_only=True):
            portfolio = row[columns["Portfolio Id"]]
            if portfolio is not None:
                indexed.setdefault(str(portfolio).strip(), []).append(
                    {name: row[index] for name, index in columns.items()}
                )
        return indexed
    finally:
        workbook.close()


def relative_path(value: str) -> Path:
    """Validate a POSIX relative path from the manifest or workbook URL."""
    if not value or any(part in {"", ".", ".."} for part in value.split("/")):
        raise MigrationError("Invalid relative path")
    if "\\" in value or any(ord(char) < 32 for char in value):
        raise MigrationError("Invalid relative path")
    return Path(value)


@contextmanager
def source_directory(root: Path, parts: tuple[str, ...]) -> Iterator[int]:
    """Open a directory below the source root without following symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def static_source(root: Path, value: Any) -> tuple[Path, bool]:
    """Resolve a DA Static URL and classify file targets for manual transfer."""
    url = urlsplit(str(value or "").strip())
    if url.scheme != "http" or url.netloc != DA_HOST or url.query or url.fragment:
        raise MigrationError("Invalid Digital Assets Static URL")
    if not url.path.startswith("/") or re.search(r"%(?:2f|5c)", url.path, re.IGNORECASE):
        raise MigrationError("Invalid Digital Assets Static URL path")
    path = relative_path(unquote(url.path[1:].removesuffix("/"), errors="strict"))
    try:
        with source_directory(root, path.parts[:-1]) as parent:
            mode = os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode
    except FileNotFoundError:
        # The workbook's file URLs have an extension even when the DA volume is unavailable.
        return path, bool(path.suffix and not url.path.endswith("/"))
    if stat.S_ISREG(mode):
        return path, True
    if not stat.S_ISDIR(mode):
        raise MigrationError("Static URL target is not a regular file or directory")
    return path, False


@contextmanager
def source_file(root: Path, path: Path) -> Iterator[BinaryIO]:
    """Open a regular source file without following symlinks or blocking on FIFOs."""
    with source_directory(root, path.parts[:-1]) as directory:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise MigrationError("Source entry is not a regular file")
            yield stream


def fingerprints(stream: BinaryIO) -> Json:
    """Measure and hash the source bytes in a single pass, then rewind."""
    before = os.fstat(stream.fileno())
    digests = {key: hashlib.new(name, usedforsecurity=False) for key, name in CHECKSUMS.items()}
    size = 0
    while chunk := stream.read(CHUNK):
        size += len(chunk)
        for digest in digests.values():
            digest.update(chunk)
    after = os.fstat(stream.fileno())
    if size != before.st_size or before.st_mtime_ns != after.st_mtime_ns:
        raise MigrationError("Source file changed while being read")
    stream.seek(0)
    return {"size": size, "checksums": {key: digest.hexdigest() for key, digest in digests.items()}}


def source_entries(root: Path, directory: Path) -> Iterator[Json]:
    """Recursively inventory regular files, rejecting symlinks and special files."""
    with source_directory(root, directory.parts) as fd:
        with os.scandir(fd) as entries:
            children = sorted((entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries)
    for name, is_directory in children:
        child = directory / relative_path(name)
        if is_directory:
            for item in source_entries(root, child):
                yield {**item, "path": (Path(name) / item["path"]).as_posix()}
        else:
            with source_file(root, child) as stream:
                yield {"path": name, **fingerprints(stream)}


def prepare(args: argparse.Namespace) -> int:
    """Join the supplied snapshots and produce a manifest with per-record blockers."""
    rows = inventory(args.inventory)
    records = read_json(args.metadata)
    overrides = read_json(args.overrides) if args.overrides else {}
    root = args.source_root.resolve()
    identifiers = {key: doi(overrides.get(str(record["portfolio_id"]), {}).get(
        "doi", record["scraped_metadata"]["doi"])) for key, record in records.items()}
    counts = Counter(identifiers.values())
    portfolios = Counter(str(record["portfolio_id"]) for record in records.values())
    datasets = []
    for ldc_id, record in sorted(records.items()):
        portfolio = str(record["portfolio_id"])
        override = overrides.get(portfolio, {})
        identifier = identifiers[ldc_id]
        citation = record["doi_metadata"] or {}
        matches = rows.get(portfolio, [])
        problems = []
        if not re.fullmatch(r"10\.\d{4,}/[^\s]+", identifier) or counts[identifier] != 1:
            problems.append("Missing, invalid or duplicate DOI")
        if citation and doi(citation.get("doi")) != identifier and "doi" not in override:
            problems.append("DataCite DOI differs from scraped DOI")
        if len(matches) != 1 or portfolios[portfolio] != 1:
            problems.append("Portfolio ID does not identify one record in each input")
        else:
            row = matches[0]
            if str(row["MMS Id"]).strip() != str(record["mmsid"]):
                problems.append("Workbook MMS ID differs")
            if str(row["LDC Catalog number"]).strip().casefold() != ldc_id.casefold():
                problems.append("Workbook LDC catalog number differs")
            if row["Added to Dataverse"] and override.get("includeExistingFlag") is not True:
                problems.append("Workbook flags a prior Dataverse load")
        restricted = override.get("restrictFiles")
        if not isinstance(restricted, bool):
            problems.append("Set restrictFiles to true or false after reviewing access terms")
        if not override.get("license") and not override.get("termsOfUse"):
            problems.append("Supply the reviewed license or custom terms of use")
        payload = dataset_json(record, override)
        if not citation:
            names = {item["typeName"] for item in payload["datasetVersion"]["metadataBlocks"]
                     ["citation"]["fields"] if item["value"]}
            if not {"title", "author", "dsDescription"} <= names:
                problems.append("Supply title, author and description for missing DataCite metadata")
        files = []
        directory = None
        source_path = None
        manual_transfer = False
        if len(matches) == 1:
            try:
                path, manual_transfer = static_source(root, matches[0][STATIC_URL])
                source_path = path.as_posix()
                if manual_transfer:
                    problems.append("Static URL points to a file; manual transfer required")
                else:
                    directory = source_path
                    files = list(source_entries(root, path))
                    if not files:
                        problems.append("Source directory contains no files")
            except (MigrationError, UnicodeError, ValueError) as error:
                problems.append(str(error) if isinstance(error, MigrationError)
                                else "Invalid Digital Assets Static URL")
            except OSError as error:
                problems.append(f"Unable to inventory source directory (errno {error.errno})")
        datasets.append({"portfolio_id": portfolio, "ldc_id": ldc_id, "doi": identifier,
                         "directory": directory, "source_path": source_path,
                         "manual_transfer": manual_transfer, "files": files, "blockers": problems,
                         "restrict_files": restricted, "payload": payload,
                         "source_licenses": record["scraped_metadata"].get("licenses"),
                         "datacite_rights": citation.get("rightsList")})
    write_json(args.manifest, {"version": 1, "datasets": datasets})
    ready = sum(not dataset["blockers"] for dataset in datasets)
    print(f"Prepared {len(datasets)} records, {ready} ready for load.")
    return 0


class Dataverse:
    """Use the Dataverse 6.11 native API with separate upload and import credentials."""

    def __init__(self, client: httpx.Client, collection: str) -> None:
        self.client = client
        self.collection = collection

    def call(self, method: str, path: str, *, missing: bool = False, **kwargs: Any) -> Any:
        """Return the API envelope without printing response bodies or request headers."""
        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.RequestError as error:
            raise MigrationError(f"Dataverse {method} request failed ({type(error).__name__})") from None
        if missing and response.status_code == 404:
            return None
        if not response.is_success:
            raise MigrationError(f"Dataverse {method} request returned HTTP {response.status_code}")
        try:
            envelope = response.json()
        except ValueError:
            raise MigrationError("Dataverse returned an invalid JSON response") from None
        if not isinstance(envelope, dict) or envelope.get("status") != "OK":
            raise MigrationError("Dataverse reported an unsuccessful operation")
        return envelope

    def lookup(self, identifier: str) -> Json | None:
        """Look up the latest visible version by DOI."""
        result = self.call("GET", DATASET, missing=True, params={"persistentId": f"doi:{identifier}"})
        return result["data"] if result else None

    def validate(self, payload: Json, headers: dict[str, str]) -> None:
        """Validate draft metadata against the target collection's rules."""
        self.call("POST", f"/api/dataverses/{self.collection}/validateDatasetJson",
                  headers=headers, json=payload)

    def import_draft(self, dataset: Json, headers: dict[str, str]) -> int:
        """Import the existing DOI as a draft."""
        result = self.call("POST", f"/api/dataverses/{self.collection}/datasets/:import", headers=headers,
                           params={"pid": f"doi:{dataset['doi']}", "release": "no"},
                           json=dataset["payload"])
        return int(result["data"]["id"])

    def download_matches(self, file_id: int, expected: Json) -> bool:
        """Stream original bytes to verify fixity independently of registration metadata."""
        digest = hashlib.sha256()
        size = 0
        try:
            with self.client.stream("GET", f"/api/access/datafile/{file_id}",
                                    params={"format": "original"}) as response:
                if not response.is_success:
                    raise MigrationError(f"Dataverse download returned HTTP {response.status_code}")
                for chunk in response.iter_bytes(CHUNK):
                    size += len(chunk)
                    if size > expected["size"]:
                        return False
                    digest.update(chunk)
        except httpx.RequestError as error:
            raise MigrationError(f"Dataverse download failed ({type(error).__name__})") from None
        return size == expected["size"] and digest.hexdigest() == expected["checksums"]["SHA-256"]

    def files(self, draft_id: int) -> dict[str, Json]:
        """Read all draft file metadata and reject duplicate destination paths."""
        files: dict[str, Json] = {}
        offset = 0
        while True:
            page = self.call("GET", f"/api/datasets/{draft_id}/versions/:draft/files",
                             params={"limit": 500, "offset": offset})
            for entry in page["data"]:
                directory = entry.get("directoryLabel")
                name = entry["dataFile"]["filename"]
                path = f"{directory}/{name}" if directory else name
                if path in files:
                    raise MigrationError("Dataverse draft contains duplicate relative file paths")
                files[path] = entry
            offset += len(page["data"])
            if offset >= page.get("totalCount", offset):
                return files
            if not page["data"]:
                raise MigrationError("Dataverse returned an incomplete file listing")

    def add(self, draft_id: int, path: Path, stream: BinaryIO, restricted: bool) -> Json:
        """Stream one file to Dataverse and return its registered metadata."""
        parameters = {"restrict": restricted, "tabIngest": False}
        if path.parent != Path("."):
            parameters["directoryLabel"] = path.parent.as_posix()
        result = self.call("POST", f"/api/datasets/{draft_id}/add",
                           data={"jsonData": json.dumps(parameters)},
                           files={"file": (path.name, stream)})
        uploaded = result["data"]["files"]
        if len(uploaded) != 1:
            raise MigrationError("Dataverse did not register exactly one file")
        return uploaded[0]


def compare(expected: Json, actual: Json | None, restricted: bool) -> str:
    """Classify a destination file using size, fixity, and its access flag."""
    if actual is None:
        return "missing"
    data = actual["dataFile"]
    if data.get("filesize") != expected["size"] or actual.get("restricted") is not restricted:
        return "conflict"
    checksum = data.get("checksum") or {}
    digest = expected["checksums"].get(checksum.get("type"))
    if not digest or not checksum.get("value"):
        return "unverified"
    return "verified" if digest == checksum["value"].lower() else "conflict"


@contextmanager
def upload_stream(stream: BinaryIO, path: Path, scratch: Path) -> Iterator[tuple[Path, BinaryIO]]:
    """Wrap original ZIP files in a seekable, uncompressed outer ZIP."""
    if path.suffix.lower() != ".zip":
        yield path, stream
        return
    with tempfile.TemporaryFile(dir=scratch) as outer:
        with ZipFile(outer, "w", compression=ZIP_STORED) as archive:
            with archive.open(path.name, "w", force_zip64=True) as member:
                while chunk := stream.read(CHUNK):
                    member.write(chunk)
        outer.seek(0)
        yield path.with_name(path.name + ".zip"), outer


def checked_draft(api: Dataverse, dataset: Json, draft_id: int) -> Json:
    """Require the checkpointed DOI to resolve to the same unpublished draft."""
    current = api.lookup(dataset["doi"])
    if (current is None or current["id"] != draft_id or current.get("publicationDate")
            or current["latestVersion"]["versionState"] != "DRAFT"):
        raise MigrationError("DOI does not resolve to the checkpointed unpublished draft")
    return current["latestVersion"]


def load_dataset(api: Dataverse, dataset: Json, args: argparse.Namespace,
                 database: sqlite3.Connection, key: tuple[str, str, str]) -> None:
    """Create or resume a draft and checkpoint every verified registration."""
    if len(dataset["files"]) > args.max_files:
        raise MigrationError("Dataset exceeds the configured file-count limit")
    expected = {entry["path"]: entry for entry in dataset["files"]}
    if len(expected) != len(dataset["files"]):
        raise MigrationError("Manifest contains duplicate file paths")
    for name in expected:
        relative_path(name)
    source = args.source_root.resolve(strict=True)
    directory = relative_path(dataset["directory"])
    with source_directory(source, directory.parts):
        pass
    saved = database.execute(
        "SELECT id, fingerprint FROM drafts WHERE origin=? AND collection=? AND doi=?", key
    ).fetchone()
    fingerprint = hashlib.sha256(json.dumps(dataset, sort_keys=True).encode()).hexdigest()
    draft_id = saved[0] if saved else None
    if saved and fingerprint != saved[1]:
        raise MigrationError("Manifest differs from the checkpointed transfer")
    if args.recover_draft_id is not None and (not saved or draft_id is not None):
        raise MigrationError("Draft recovery requires an unconfirmed migration import")
    if draft_id is None:
        # A reader can lack permission to see another draft. Use the importer for this lookup.
        token = os.environ.get("DATAVERSE_IMPORT_TOKEN")
        if not token:
            raise MigrationError("DATAVERSE_IMPORT_TOKEN is required to create or recover a draft")
        headers = {"X-Dataverse-key": token}
        existing = api.call("GET", DATASET, missing=True, headers=headers,
                            params={"persistentId": f"doi:{dataset['doi']}"})
        if args.recover_draft_id is not None:
            if existing is None or existing["data"]["id"] != args.recover_draft_id:
                raise MigrationError("Recovery draft ID does not match the DOI")
            contents = api.call("GET", f"/api/dataverses/{api.collection}/contents", headers=headers)
            draft_id = args.recover_draft_id
            if not any(item["type"] == "dataset" and item["id"] == draft_id
                       for item in contents["data"]):
                raise MigrationError("Recovery draft is outside the target collection")
            checked_draft(api, dataset, draft_id)
        else:
            if existing is not None:
                raise MigrationError("DOI already exists without a confirmed migration draft ID")
            if saved and not args.retry_unconfirmed:
                raise MigrationError("Prior draft import is unconfirmed; inspect server activity")
            api.validate(dataset["payload"], headers)
            with database:
                database.execute("INSERT OR IGNORE INTO drafts VALUES (?, ?, ?, NULL, ?)",
                                 (*key, fingerprint))
            draft_id = api.import_draft(dataset, headers)
        with database:
            database.execute("UPDATE drafts SET id=? WHERE origin=? AND collection=? AND doi=?",
                             (draft_id, *key))
    checked_draft(api, dataset, draft_id)
    actual = api.files(draft_id)
    if actual.keys() - expected.keys():
        raise MigrationError("Draft contains unexpected file paths")
    for path, entry in actual.items():
        if compare(expected[path], entry, dataset["restrict_files"]) != "verified":
            raise MigrationError("Draft contains a conflicting or unverified file")
    pending = {name for (name,) in database.execute(
        "SELECT path FROM files WHERE origin=? AND collection=? AND doi=? AND status='pending'", key
    )}
    for name, entry in expected.items():
        path = relative_path(name)
        state = "verified" if name in actual else "administrator-transfer-required"
        archive_margin = 65_536 if path.suffix.lower() == ".zip" else 0
        if name not in actual and entry["size"] + archive_margin <= args.max_upload_bytes:
            if name in pending and not args.retry_unconfirmed:
                raise MigrationError("Prior upload is unconfirmed; inspect the draft and server activity")
            with source_file(source, directory / path) as stream:
                if fingerprints(stream) != {"size": entry["size"], "checksums": entry["checksums"]}:
                    raise MigrationError("Source file differs from the manifest")
                with upload_stream(stream, path, args.scratch) as (upload_path, payload):
                    with database:
                        database.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, 'pending')",
                                         (*key, name, entry["checksums"]["SHA-256"]))
                    uploaded = api.add(draft_id, upload_path, payload, dataset["restrict_files"])
            label = uploaded.get("directoryLabel")
            filename = uploaded["dataFile"]["filename"]
            registered_path = f"{label}/{filename}" if label else filename
            if registered_path != name or compare(entry, uploaded, dataset["restrict_files"]) != "verified":
                raise MigrationError("Dataverse registered a file that differs from the manifest")
            state = "verified"
        with database:
            database.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, ?)",
                             (*key, name, entry["checksums"]["SHA-256"], state))


def reconcile(api: Dataverse, dataset: Json, draft_id: int, args: argparse.Namespace) -> Json:
    """Report expected and actual file outcomes and current metadata for manual review."""
    version = checked_draft(api, dataset, draft_id)
    actual = api.files(draft_id)
    files = []
    for entry in dataset["files"]:
        path = entry["path"]
        observed = actual.pop(path, None)
        status = compare(entry, observed, dataset["restrict_files"])
        overhead = 65_536 if Path(path).suffix.lower() == ".zip" else 0
        if observed and args.verify_downloads and status in {"verified", "unverified"}:
            status = ("verified" if api.download_matches(observed["dataFile"]["id"], entry)
                      else "conflict")
        if status == "missing" and entry["size"] + overhead > args.max_upload_bytes:
            status = "administrator-transfer-required"
        files.append({"path": path, "status": status, "size": entry["size"],
                      "sha256": entry["checksums"]["SHA-256"],
                      "remote": observed})
    files.extend({"path": path, "status": "unexpected", "remote": entry}
                 for path, entry in actual.items())
    return {"draft_id": draft_id, "files": files, "expected_metadata": dataset["payload"],
            "actual_metadata": {key: version.get(key) for key in
                                ("metadataBlocks", "license", "termsOfUse", "termsOfAccess",
                                 "fileAccessRequest")}}


def run_batch(args: argparse.Namespace) -> int:
    """Run a selected batch and persist a report even when individual datasets fail."""
    url = urlsplit(args.url)
    if url.scheme != "https" or not url.hostname or url.username or url.password or (
        url.path not in ("", "/") or url.query or url.fragment
    ):
        raise MigrationError("Dataverse URL must be an HTTPS origin")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.collection):
        raise MigrationError("Invalid collection alias")
    token = os.environ.get("DATAVERSE_TOKEN")
    if not token:
        raise MigrationError("DATAVERSE_TOKEN is required")
    if args.report.exists():
        raise MigrationError("Report already exists")
    if args.timeout <= 0 or args.max_upload_bytes <= 0 or (args.action == "load" and args.max_files <= 0):
        raise MigrationError("Transfer limits must be positive")
    manifest = read_json(args.manifest)
    if manifest.get("version") != 1:
        raise MigrationError("Unsupported manifest version")
    selected = set(args.portfolio)
    if args.action == "load" and (args.retry_unconfirmed or args.recover_draft_id is not None):
        if len(selected) != 1:
            raise MigrationError("Recovery options require exactly one selected Portfolio ID")
    datasets = [item for item in manifest["datasets"] if item["portfolio_id"] in selected]
    if Counter(item["portfolio_id"] for item in datasets) != Counter(selected):
        raise MigrationError("Each selected Portfolio ID must identify exactly one manifest record")
    origin = args.url.rstrip("/")
    report = []
    # Keep one writer per state database. The lock covers API requests as well as checkpoint commits.
    lock_path = args.state.with_name(args.state.name + ".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MigrationError("Another command is using this migration state") from None
        flags = os.O_RDWR | os.O_NOFOLLOW
        if args.action == "load":
            flags |= os.O_CREAT
        os.close(os.open(args.state, flags, 0o600))
        with closing(sqlite3.connect(args.state)) as database, httpx.Client(
            base_url=origin, headers={"X-Dataverse-key": token}, timeout=httpx.Timeout(args.timeout, connect=30),
            follow_redirects=False,
        ) as client:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS drafts (
                  origin TEXT, collection TEXT, doi TEXT, id INTEGER, fingerprint TEXT,
                  PRIMARY KEY (origin, collection, doi)
                );
                CREATE TABLE IF NOT EXISTS files (
                  origin TEXT, collection TEXT, doi TEXT, path TEXT, sha256 TEXT, status TEXT,
                  PRIMARY KEY (origin, collection, doi, path)
                );
            """)
            api = Dataverse(client, args.collection)
            for dataset in datasets:
                key = (origin, args.collection, dataset["doi"])
                result = {"portfolio_id": dataset["portfolio_id"], "doi": dataset["doi"],
                          "blockers": dataset["blockers"],
                          "source_path": dataset.get("source_path"),
                          "manual_transfer": dataset.get("manual_transfer", False)}
                report.append(result)
                if dataset["blockers"]:
                    continue
                try:
                    if args.action == "load":
                        try:
                            load_dataset(api, dataset, args, database, key)
                        except MigrationError as error:
                            result["error"] = str(error)
                    saved = database.execute(
                        "SELECT id FROM drafts WHERE origin=? AND collection=? AND doi=?", key
                    ).fetchone()
                    if saved and saved[0] is not None:
                        result.update(reconcile(api, dataset, saved[0], args))
                    elif "error" not in result:
                        raise MigrationError("No migration checkpoint for this DOI")
                except MigrationError as error:
                    result.setdefault("error", str(error))
                except OSError as error:
                    result["error"] = f"Local I/O error (errno {error.errno})"
                except (KeyError, TypeError, ValueError):
                    result["error"] = "Unexpected API response or invalid migration input"
    write_json(args.report, {"origin": origin, "collection": args.collection, "datasets": report})
    return int(any(item["blockers"] or item.get("error") or
                   any(entry["status"] != "verified" for entry in item.get("files", []))
                   for item in report))


def main() -> int:
    """Run the requested migration command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    planning = commands.add_parser("prepare")
    for name in ("inventory", "metadata", "manifest"):
        planning.add_argument(f"--{name}", type=Path, required=True)
    planning.add_argument("--overrides", type=Path)
    planning.add_argument("--source-root", type=Path, default=DA_ROOT)
    for action in ("load", "reconcile"):
        command = commands.add_parser(action)
        for name in ("manifest", "state", "report"):
            command.add_argument(f"--{name}", type=Path, required=True)
        command.add_argument("--url", required=True)
        command.add_argument("--collection", required=True)
        command.add_argument("--portfolio", action="append", required=True)
        command.add_argument("--max-upload-bytes", type=int, required=True)
        command.add_argument("--timeout", type=float, default=300, help="HTTP inactivity timeout in seconds")
        command.add_argument("--verify-downloads", action="store_true")
        if action == "load":
            recovery = command.add_mutually_exclusive_group()
            recovery.add_argument("--retry-unconfirmed", action="store_true")
            recovery.add_argument("--recover-draft-id", type=int)
            command.add_argument("--max-files", type=int, required=True)
            command.add_argument("--source-root", type=Path, default=DA_ROOT)
            command.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args()
    try:
        return prepare(args) if args.action == "prepare" else run_batch(args)
    except MigrationError as error:
        print(error, file=sys.stderr)
    except (OSError, sqlite3.Error) as error:
        print(f"Local operation failed ({type(error).__name__})", file=sys.stderr)
    except (KeyError, TypeError, ValueError):
        print("Invalid migration input or workbook schema", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
