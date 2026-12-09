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

Keep the frozen metadata JSON outside version control. It is keyed by LDC
catalog number and supplies each record’s `digital_assets_link`.
The CLI translates `http://digitalassets.lib.berkeley.edu/` to `/srv/da/`
and inventories directory targets. Use `--source-root` if that filesystem
is mounted elsewhere. URLs that identify individual files are flagged
for manual transfer with the relative source path.

Supply reviewed record overrides in a separate JSON. Each loadable record
requires a boolean `restrictFiles` before file loading. That setting applies to
every file in the dataset. A Dataverse license or `termsOfUse` is optional at
draft creation. Supply
`termsOfAccess` and `fileAccessRequest` as appropriate. Use `metadataBlocks` to
add or replace fields in native Dataverse JSON. Include required collection
fields such as subject and dataset contact when the snapshot lacks them.
DataCite's source publication year maps to the citation block's
`productionDate` and can be overridden.

```json
{
  "LDC2024T01": {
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
Use the `doi` override only for an independently verified correction. An
existing DOI on the target requires a matching migration checkpoint.

## Prepare the manifest

```sh
uv run --locked python migrate.py prepare \
  --metadata work/metadata.json \
  --overrides work/overrides.json --manifest work/manifest.json
```

Review `draft_blockers` for metadata and identifier issues. Review
`file_blockers` for access decisions and source-file issues. A manual-transfer
URL or an unavailable source directory can still have a draft created.
Generate a new manifest when the file inventory becomes available.

## Create drafts

Set `DATAVERSE_IMPORT_TOKEN` through your approved credential mechanism.
This account requires Dataverse superuser permissions to import existing DOIs.
Use a staging origin and staging-safe DOI configuration for the pilot.

```sh
uv run --locked python migrate.py create-drafts \
  --url "$DATAVERSE_ORIGIN" --collection "$DATAVERSE_COLLECTION" \
  --manifest work/manifest.json --state work/staging.sqlite \
  --ldc LDC2024T01 --report work/staging-drafts-01.json
```

Repeat `--ldc` to select multiple records. The report provides draft IDs
for manual review, including drafts whose files need manual handling. When
the manifest supplies neither a license nor terms of use, the report marks
terms as pending review and shows any license or terms Dataverse reports. The
state database binds each draft to its DOI and input metadata.

If an import response is lost, verify the draft in Dataverse before using
`create-drafts --recover-draft-id` with its numeric ID. Recovery checks the
DOI, collection, and unpublished state. If you confirm the earlier import
finished without creating a draft, use `create-drafts --retry-unconfirmed`.
Both options apply to a single selected record.

## Load files

Set `DATAVERSE_TOKEN` for an account with permission to view and edit drafts
in the target collection. Reuse the state database from draft creation.
A refreshed file inventory is accepted before loading starts if the draft
metadata is the same. After loading starts, keep that inventory and its source
bytes stable for retries and reconciliation.

```sh
uv run --locked python migrate.py load-files \
  --url "$DATAVERSE_ORIGIN" --collection "$DATAVERSE_COLLECTION" \
  --manifest work/manifest.json --state work/staging.sqlite \
  --scratch work/scratch \
  --max-upload-bytes "$HTTP_FILE_CAP" --max-files "$DATASET_FILE_CAP" \
  --ldc LDC2024T01 --report work/staging-load-01.json
```

The byte limit is the tested HTTP upload envelope, with an allowance for
the outer ZIP on original ZIPs. The file-count limit is the effective dataset
cap. Establish both on staging. Outer ZIP creation uses bounded memory and
needs scratch space approximately equal to the largest original ZIP handled
over HTTP. `--timeout` sets the HTTP inactivity timeout in seconds (default 300).

If an upload is interrupted, rerun with the same manifest and state and a new
report path. The CLI checks the draft and skips matching registered files.
If an earlier upload is unconfirmed and still absent, check that the server
has finished handling it before using `load-files --retry-unconfirmed` for
that record. To resume an existing checkpoint from the combined `load`
command, start with its original manifest and use `load-files`. The CLI
updates the checkpoint on first use. Use the original manifest once to
resume a checkpoint that previously included the Portfolio ID in its
metadata fingerprint. Subsequent runs can use the regenerated manifest.

## Reconcile and hand off

```sh
uv run --locked python migrate.py reconcile \
  --url "$DATAVERSE_ORIGIN" --collection "$DATAVERSE_COLLECTION" \
  --manifest work/manifest.json --state work/staging.sqlite \
  --max-upload-bytes "$HTTP_FILE_CAP" --ldc LDC2024T01 \
  --report work/staging-reconciliation-01.json
```

Reconciliation compares relative paths, reported file sizes, and access
flags. An exit status of 1 means
at least one selected record has a blocker, error, or file that requires
attention. For records with file blockers, the report lists any registered files for
manual review.

Give the administrator the draft ID and source details for manual-transfer
URLs and oversized files marked `administrator-transfer-required`. The administrator verifies the copied bytes before
registering files through the file-backed out-of-band workflow. Rerun
reconciliation with the same checkpoint after registration. A dataset that
exceeds the configured file-count cap needs a separate decision about the cap
or the dataset packaging. Check that the staging pilot covers the largest
representative file, an original ZIP, nested paths, and a high-file-count
dataset before starting production batches.
