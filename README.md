# Digital Assets to Dataverse migration

This one-off CLI prepares and loads LDC datasets into unpublished Dataverse 6.11
drafts for [LIBIT-11430](https://ucblib.atlassian.net/browse/LIBIT-11430).
Human reviewers receive draft IDs, file results, and both expected and observed
metadata and access values.

## Setup

Run on macOS or Linux with Python 3.11+ and [uv](https://docs.astral.sh/uv/).
Use a private working directory on a local filesystem for inputs, manifests,
checkpoints, and reports. Use a separate state database per environment and
reuse that database for every run against the same environment.

```sh
uv sync --locked
uv run --locked python -m pytest
mkdir -p work/scratch
```

Keep the frozen XLSX and JSON snapshots outside version control. The XLSX tab
`Copy of Original Sheet1` supplies the Portfolio ID, MMS ID, catalog number, and
prior-load flag. It also supplies the `Portfolio Static URL (override)` used
to locate source files. The CLI translates
`http://digitalassets.lib.berkeley.edu/` to `/srv/da/` and inventories directory
targets. Use `--source-root` if that filesystem is mounted at a different path.
Static URLs that identify individual files are flagged for manual transfer
with the relative source path. The metadata JSON is keyed by LDC catalog number.

Supply reviewed record overrides in a separate JSON. Each loadable record
requires a boolean `restrictFiles` and either a Dataverse license name or
`termsOfUse`. `restrictFiles` applies to every file in that dataset. Supply
`termsOfAccess` and `fileAccessRequest` as appropriate. Use `metadataBlocks` to
add or replace fields in native Dataverse JSON. Include required collection
fields such as subject and dataset contact when the snapshot lacks them.
DataCite's source publication year maps to the citation block's
`productionDate` and can be overridden.

```json
{
  "123456789012345678": {
    "restrictFiles": true,
    "termsOfUse": "Example reviewed terms",
    "termsOfAccess": "Example reviewed access terms",
    "fileAccessRequest": false,
    "metadataBlocks": {
      "citation": {
        "fields": [
          {
            "typeName": "subject",
            "typeClass": "controlledVocabulary",
            "multiple": true,
            "value": ["Arts and Humanities"]
          }
        ]
      }
    }
  }
}
```

The manifest carries the scraped license and DataCite rights for review.
Use the `doi` override only for an independently verified correction, and
`includeExistingFlag: true` only after resolving a prior-load flag. Any
existing DOI on the target still requires a matching migration checkpoint.

## Prepare and load

```sh
uv run --locked python migrate.py prepare \
  --inventory work/inventory.xlsx --metadata work/metadata.json \
  --overrides work/overrides.json --manifest work/manifest.json
```

Review `blockers` in the manifest. Any affected record is skipped at load time.
Use a new output filename if regenerating the manifest. Freeze the manifest
after a draft or an attempted import has been checkpointed for that record.
Keep the source bytes stable from preparation through transfer.

Set `DATAVERSE_TOKEN` through your approved credential mechanism. It needs
permission to view and edit drafts in the target collection. Initial DOI imports
and recovery of an unconfirmed import also require
`DATAVERSE_IMPORT_TOKEN` with Dataverse superuser permissions. Use a staging
origin and staging-safe DOI configuration for the pilot.

```sh
uv run --locked python migrate.py load \
  --url "$DATAVERSE_ORIGIN" --collection "$DATAVERSE_COLLECTION" \
  --manifest work/manifest.json --state work/staging.sqlite \
  --scratch work/scratch \
  --max-upload-bytes "$HTTP_FILE_CAP" --max-files "$DATASET_FILE_CAP" \
  --portfolio 123456789012345678 --report work/staging-load-01.json
```

Repeat `--portfolio` to select multiple records. The byte limit is the tested
HTTP upload envelope, with an allowance for the outer ZIP on original ZIPs.
The file-count limit is the effective dataset cap. Establish both on staging.
Outer ZIP creation uses bounded memory and needs scratch space approximately
equal to the largest original ZIP handled over HTTP. `--timeout` sets the HTTP
inactivity timeout in seconds (default 300).

If the process stops, rerun with the same manifest and state and a new report
path. The CLI looks up the current draft and skips matching registered files.
If an earlier upload is unconfirmed and still absent, check that the server
has finished handling it before using `--retry-unconfirmed`. For a lost
import response, verify the draft in Dataverse before using
`--recover-draft-id` with its numeric ID. Recovery checks the DOI, collection,
and unpublished draft state. Both options apply to a single selected record.

## Reconcile and hand off

```sh
uv run --locked python migrate.py reconcile \
  --url "$DATAVERSE_ORIGIN" --collection "$DATAVERSE_COLLECTION" \
  --manifest work/manifest.json --state work/staging.sqlite \
  --max-upload-bytes "$HTTP_FILE_CAP" --portfolio 123456789012345678 \
  --verify-downloads --report work/staging-reconciliation-01.json
```

Use `--verify-downloads` during staging to stream original files back and check
their SHA-256 hashes. Without that option, reconciliation uses Dataverse's
reported byte sizes and supported checksum values. An exit status of 1 means
at least one selected record has a blocker, error, or file that requires
attention. Reconciliation leaves review decisions with the reviewer.

Give the administrator the manifest and the `administrator-transfer-required`
entries for oversized files. The administrator verifies the copied bytes before
registering files through the file-backed out-of-band workflow. Rerun
reconciliation with the same checkpoint after registration. A dataset that
exceeds the configured file-count cap needs a separate decision about the cap
or the dataset packaging. Check that the staging pilot covers the largest
representative file, an original ZIP, nested paths, and a high-file-count
dataset before starting production batches.
