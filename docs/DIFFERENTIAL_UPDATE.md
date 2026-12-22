```bash

cd /mnt/bulk/openalex
# Pull only works
aws s3 sync "s3://openalex/data/jsonl/works" "openalex-snapshot/data/jsonl/works" --no-sign-request --delete
# Pull everything
aws s3 sync "s3://openalex" "openalex-snapshot" --no-sign-request

# update package if needed 
cd /mnt/bulk/openalex/nacsos-academic-search
git pull origin main
uv sync

# run sync script
# update the last-update and use a separate log/progress file per sync
uv run snapshot snapshot update \
    --last-update=2026-06-26 \
    --log-file="../ingest_20261222.log" \
    --progress-file="../ingest-progress_20261222.log" \
    --snapshot=/mnt/bulk/openalex/openalex-snapshot \
    --config-file=conf/secret-temp.env \
    --ingest-batchsize=10000 \
    --delete-batchsize=10000 \
    --commit-interval=100000 \
    --collection=all \
    --loglevel="INFO" 
```