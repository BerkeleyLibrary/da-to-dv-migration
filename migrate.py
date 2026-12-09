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

CHUNK = 1024 * 1024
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


def relative_path(value: str) -> Path:
    """Validate a POSIX relative path from the manifest or DA URL."""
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


def da_source(root: Path, value: Any) -> tuple[Path, bool]:
    """Resolve a DA DA URL and classify file targets for manual transfer."""
    url = urlsplit(str(value or "").strip())
    if url.scheme != "http" or url.netloc != DA_HOST or url.query or url.fragment:
        raise MigrationError("Invalid Digital Assets URL")
    if not url.path.startswith("/") or re.search(r"%(?:2f|5c)", url.path, re.IGNORECASE):
        raise MigrationError("Invalid Digital Assets URL path")
    path = relative_path(unquote(url.path[1:].removesuffix("/"), errors="strict"))
    try:
        with source_directory(root, path.parts[:-1]) as parent:
            mode = os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode
    except FileNotFoundError:
        # The supplied file URLs have an extension even when the DA volume is unavailable.
        return path, bool(path.suffix and not url.path.endswith("/"))
    if stat.S_ISREG(mode):
        return path, True
    if not stat.S_ISDIR(mode):
        raise MigrationError("DA URL target is not a regular file or directory")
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
    """Prepare a manifest from the metadata JSON and source filesystem."""
    records = read_json(args.metadata)
    overrides = read_json(args.overrides) if args.overrides else {}
    root = args.source_root.resolve()
    identifiers = {key: doi(overrides.get(key, {}).get(
        "doi", record["scraped_metadata"]["doi"])) for key, record in records.items()}
    counts = Counter(identifiers.values())
    datasets = []
    for ldc_id, record in sorted(records.items()):
        override = overrides.get(ldc_id, {})
        identifier = identifiers[ldc_id]
        citation = record["doi_metadata"] or {}
        draft_blockers = []
        if not re.fullmatch(r"10\.\d{4,}/[^\s]+", identifier) or counts[identifier] != 1:
            draft_blockers.append("Missing, invalid or duplicate DOI")
        if citation and doi(citation.get("doi")) != identifier and "doi" not in override:
            draft_blockers.append("DataCite DOI differs from scraped DOI")
        if record.get("ldc_id") != ldc_id:
            draft_blockers.append("LDC catalog number differs from the metadata JSON key")
        restricted = override.get("restrictFiles")
        payload = dataset_json(record, override)
        if not citation:
            names = {item["typeName"] for item in payload["datasetVersion"]["metadataBlocks"]
                     ["citation"]["fields"] if item["value"]}
            if not {"title", "author", "dsDescription"} <= names:
                draft_blockers.append("Supply title, author and description for missing DataCite metadata")
        file_blockers = []
        if not isinstance(restricted, bool):
            file_blockers.append("Set restrictFiles to true or false after reviewing access terms")
        files = []
        directory = None
        source_path = None
        manual_transfer = False
        try:
            path, manual_transfer = da_source(root, record.get("digital_assets_link"))
            source_path = path.as_posix()
            if manual_transfer:
                file_blockers.append("DA URL points to a file; manual transfer required")
            else:
                directory = source_path
                files = list(source_entries(root, path))
                if not files:
                    file_blockers.append("Source directory contains no files")
        except (MigrationError, UnicodeError, ValueError) as error:
            file_blockers.append(str(error) if isinstance(error, MigrationError)
                            else "Invalid Digital Assets URL")
        except OSError as error:
            file_blockers.append(f"Unable to inventory source directory (errno {error.errno})")
        datasets.append({"ldc_id": ldc_id, "doi": identifier,
                         "directory": directory, "source_path": source_path,
                         "manual_transfer": manual_transfer, "files": files,
                         "draft_blockers": draft_blockers, "file_blockers": file_blockers,
                         "restrict_files": restricted, "payload": payload,
                         "source_licenses": record["scraped_metadata"].get("licenses"),
                         "datacite_rights": citation.get("rightsList")})
    write_json(args.manifest, {"version": 2, "datasets": datasets})
    drafts = sum(not dataset["draft_blockers"] for dataset in datasets)
    print(f"Prepared {len(datasets)} records, {drafts} ready for draft creation.")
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

    def validate(self, payload: Json) -> None:
        """Validate draft metadata against the target collection's rules."""
        self.call("POST", f"/api/dataverses/{self.collection}/validateDatasetJson",
                  json=payload)

    def import_draft(self, dataset: Json) -> int:
        """Import the existing DOI as a draft."""
        result = self.call("POST", f"/api/dataverses/{self.collection}/datasets/:import",
                           params={"pid": f"doi:{dataset['doi']}", "release": "no"},
                           json=dataset["payload"])
        return int(result["data"]["id"])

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
    """Classify a destination file using its reported size and access flag."""
    if actual is None:
        return "missing"
    data = actual["dataFile"]
    if data.get("filesize") != expected["size"] or actual.get("restricted") is not restricted:
        return "conflict"
    return "matched"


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


def fingerprint(value: Any) -> str:
    """Hash checkpoint data using the original database serialization."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def metadata_fingerprint(dataset: Json) -> str:
    """Bind the draft to its input record and native metadata."""
    return fingerprint({key: dataset[key] for key in ("ldc_id", "doi", "payload")})


def file_fingerprint(dataset: Json) -> str:
    """Bind uploads to the source directory, expected files and their access flag."""
    return fingerprint({key: dataset[key] for key in ("directory", "files", "restrict_files")})


def draft_checkpoint(database: sqlite3.Connection, key: tuple[str, str, str],
                     dataset: Json) -> tuple[int | None, str | None] | None:
    """Read the draft checkpoint and upgrade a matching legacy manifest in place."""
    saved = database.execute(
        "SELECT id, fingerprint, metadata_fingerprint, file_fingerprint FROM drafts "
        "WHERE origin=? AND collection=? AND doi=?", key
    ).fetchone()
    if saved is None:
        return None
    draft_id, legacy, metadata, files = saved
    if metadata is None:
        original = {name: value for name, value in dataset.items()
                    if name not in ("draft_blockers", "file_blockers")}
        original.setdefault("blockers", dataset.get("draft_blockers", []) + dataset.get("file_blockers", []))
        if legacy != fingerprint(original):
            raise MigrationError("Use the original manifest to resume this legacy checkpoint")
        metadata = metadata_fingerprint(dataset)
        files = file_fingerprint(dataset) if draft_id is not None else None
        with database:
            database.execute("UPDATE drafts SET metadata_fingerprint=?, file_fingerprint=? "
                             "WHERE origin=? AND collection=? AND doi=?", (metadata, files, *key))
    current = metadata_fingerprint(dataset)
    if metadata != current:
        if "portfolio_id" not in dataset or metadata != fingerprint(
            {name: dataset[name] for name in ("portfolio_id", "ldc_id", "doi", "payload")}
        ):
            raise MigrationError("Metadata differs from the checkpointed draft")
        with database:
            database.execute("UPDATE drafts SET metadata_fingerprint=? "
                             "WHERE origin=? AND collection=? AND doi=?", (current, *key))
    return draft_id, files


def create_draft(api: Dataverse, dataset: Json, args: argparse.Namespace,
                 database: sqlite3.Connection, key: tuple[str, str, str]) -> Json:
    """Create or recover an unpublished draft using only the import account."""
    saved = draft_checkpoint(database, key, dataset)
    draft_id = saved[0] if saved else None
    if args.recover_draft_id is not None and (not saved or draft_id is not None):
        raise MigrationError("Draft recovery requires an unconfirmed migration import")
    if draft_id is None:
        existing = api.call("GET", DATASET, missing=True,
                            params={"persistentId": f"doi:{dataset['doi']}"})
        if args.recover_draft_id is not None:
            if existing is None or existing["data"]["id"] != args.recover_draft_id:
                raise MigrationError("Recovery draft ID does not match the DOI")
            contents = api.call("GET", f"/api/dataverses/{api.collection}/contents")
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
            api.validate(dataset["payload"])
            with database:
                database.execute(
                    "INSERT OR IGNORE INTO drafts (origin, collection, doi, metadata_fingerprint) "
                    "VALUES (?, ?, ?, ?)", (*key, metadata_fingerprint(dataset)))
            draft_id = api.import_draft(dataset)
        with database:
            database.execute("UPDATE drafts SET id=? WHERE origin=? AND collection=? AND doi=?",
                             (draft_id, *key))
    version = checked_draft(api, dataset, draft_id)
    return {"draft_id": draft_id, "actual_license": version.get("license"),
            "actual_terms_of_use": version.get("termsOfUse")}


def load_files(api: Dataverse, dataset: Json, args: argparse.Namespace,
               database: sqlite3.Connection, key: tuple[str, str, str], draft_id: int,
               saved_files: str | None) -> None:
    """Attach and checkpoint files for an existing migration draft."""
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
    expected_fingerprint = file_fingerprint(dataset)
    if saved_files is not None and saved_files != expected_fingerprint:
        raise MigrationError("File inventory differs from the checkpointed transfer")
    checked_draft(api, dataset, draft_id)
    actual = api.files(draft_id)
    if actual.keys() - expected.keys():
        raise MigrationError("Draft contains unexpected file paths")
    for path, entry in actual.items():
        if compare(expected[path], entry, dataset["restrict_files"]) != "matched":
            raise MigrationError("Draft contains a conflicting file")
    if saved_files is None:
        with database:
            database.execute("UPDATE drafts SET file_fingerprint=? "
                             "WHERE origin=? AND collection=? AND doi=?", (expected_fingerprint, *key))
    pending = {name for (name,) in database.execute(
        "SELECT path FROM files WHERE origin=? AND collection=? AND doi=? AND status='pending'", key
    )}
    for name, entry in expected.items():
        path = relative_path(name)
        state = "matched" if name in actual else "administrator-transfer-required"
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
            if registered_path != name or compare(entry, uploaded, dataset["restrict_files"]) != "matched":
                raise MigrationError("Dataverse registered a file that differs from the manifest")
            state = "matched"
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
    creating = args.action == "create-drafts"
    loading = args.action == "load-files"
    token_name = "DATAVERSE_IMPORT_TOKEN" if creating else "DATAVERSE_TOKEN"
    token = os.environ.get(token_name)
    if not token:
        raise MigrationError(f"{token_name} is required")
    if args.report.exists():
        raise MigrationError("Report already exists")
    if args.timeout <= 0 or (not creating and args.max_upload_bytes <= 0) or (loading and args.max_files <= 0):
        raise MigrationError("Transfer limits must be positive")
    manifest = read_json(args.manifest)
    if manifest.get("version") not in (1, 2):
        raise MigrationError("Unsupported manifest version")
    selected = set(args.ldc)
    if (creating or loading) and (args.retry_unconfirmed or getattr(args, "recover_draft_id", None) is not None):
        if len(selected) != 1:
            raise MigrationError("Recovery options require exactly one selected LDC catalog number")
    datasets = [item for item in manifest["datasets"] if item["ldc_id"] in selected]
    if Counter(item["ldc_id"] for item in datasets) != Counter(selected):
        raise MigrationError("Each selected LDC catalog number must identify exactly one manifest record")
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
        if creating:
            flags |= os.O_CREAT
        os.close(os.open(args.state, flags, 0o600))
        with closing(sqlite3.connect(args.state)) as database, httpx.Client(
            base_url=origin, headers={"X-Dataverse-key": token}, timeout=httpx.Timeout(args.timeout, connect=30),
            follow_redirects=False,
        ) as client:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS drafts (
                  origin TEXT, collection TEXT, doi TEXT, id INTEGER, fingerprint TEXT,
                  metadata_fingerprint TEXT, file_fingerprint TEXT,
                  PRIMARY KEY (origin, collection, doi)
                );
                CREATE TABLE IF NOT EXISTS files (
                  origin TEXT, collection TEXT, doi TEXT, path TEXT, sha256 TEXT, status TEXT,
                  PRIMARY KEY (origin, collection, doi, path)
                );
            """)
            columns = {row[1] for row in database.execute("PRAGMA table_info(drafts)")}
            if "metadata_fingerprint" not in columns:
                database.execute("ALTER TABLE drafts ADD COLUMN metadata_fingerprint TEXT")
            if "file_fingerprint" not in columns:
                database.execute("ALTER TABLE drafts ADD COLUMN file_fingerprint TEXT")
            api = Dataverse(client, args.collection)
            for dataset in datasets:
                key = (origin, args.collection, dataset["doi"])
                # Older manifests combined blockers; keep those records blocked until regenerated.
                draft_blockers = [
                    issue for issue in dataset.get("draft_blockers", dataset.get("blockers", []))
                    if issue != "Supply the reviewed license or custom terms of use"
                ]
                version = dataset["payload"]["datasetVersion"]
                file_blockers = dataset.get("file_blockers", [])
                result = {"ldc_id": dataset["ldc_id"], "doi": dataset["doi"],
                          "draft_blockers": draft_blockers, "file_blockers": file_blockers,
                          "terms_pending_review": not (version.get("license") or version.get("termsOfUse")),
                          "source_path": dataset.get("source_path"),
                          "manual_transfer": dataset.get("manual_transfer", False)}
                report.append(result)
                if draft_blockers:
                    continue
                try:
                    if creating:
                        result.update(create_draft(api, dataset, args, database, key))
                        continue
                    saved = draft_checkpoint(database, key, dataset)
                    if saved is None or saved[0] is None:
                        raise MigrationError("Create and checkpoint the draft before loading or reconciling files")
                    draft_id, saved_files = saved
                    result["draft_id"] = draft_id
                    if loading and not file_blockers:
                        try:
                            load_files(api, dataset, args, database, key, draft_id, saved_files)
                        except MigrationError as error:
                            result["error"] = str(error)
                    if not file_blockers:
                        if saved_files is not None and saved_files != file_fingerprint(dataset):
                            raise MigrationError("File inventory differs from the checkpointed transfer")
                        result.update(reconcile(api, dataset, draft_id, args))
                    else:
                        checked_draft(api, dataset, draft_id)
                        if args.action == "reconcile":
                            result["files"] = [
                                {"path": path, "status": "manual-review", "remote": entry}
                                for path, entry in api.files(draft_id).items()
                            ]
                except MigrationError as error:
                    result.setdefault("error", str(error))
                except OSError as error:
                    result["error"] = f"Local I/O error (errno {error.errno})"
                except (KeyError, TypeError, ValueError):
                    result["error"] = "Unexpected API response or invalid migration input"
    write_json(args.report, {"origin": origin, "collection": args.collection, "datasets": report})
    return int(any(item["draft_blockers"] or item.get("error") or
                   (not creating and item["file_blockers"]) or
                   any(entry["status"] != "matched" for entry in item.get("files", []))
                   for item in report))


def main() -> int:
    """Run the requested migration command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    planning = commands.add_parser("prepare")
    for name in ("metadata", "manifest"):
        planning.add_argument(f"--{name}", type=Path, required=True)
    planning.add_argument("--overrides", type=Path)
    planning.add_argument("--source-root", type=Path, default=DA_ROOT)
    for action in ("create-drafts", "load-files", "reconcile"):
        command = commands.add_parser(action)
        for name in ("manifest", "state", "report"):
            command.add_argument(f"--{name}", type=Path, required=True)
        command.add_argument("--url", required=True)
        command.add_argument("--collection", required=True)
        command.add_argument("--ldc", action="append", required=True)
        if action != "create-drafts":
            command.add_argument("--max-upload-bytes", type=int, required=True)
        command.add_argument("--timeout", type=float, default=300, help="HTTP inactivity timeout in seconds")
        if action == "create-drafts":
            recovery = command.add_mutually_exclusive_group()
            recovery.add_argument("--retry-unconfirmed", action="store_true")
            recovery.add_argument("--recover-draft-id", type=int)
        if action == "load-files":
            command.add_argument("--retry-unconfirmed", action="store_true")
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
        print("Invalid migration input", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
