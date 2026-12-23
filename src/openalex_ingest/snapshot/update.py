import csv
import gzip
import logging
from enum import Enum
from pathlib import Path
from itertools import batched
from contextlib import contextmanager
from typing import Iterator, Annotated, Generator, Iterable, Callable, cast

import tqdm
import typer
import httpx2
import orjson as json
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from nacsos_data.models.openalex import NON_ALPHA, WorksSchema, strip_url, title_abstract
from nacsos_data.util.conf import OpenAlexConfig
from nacsos_data.util.academic.apis.openalex import translate_work_to_solr
from openalex_ingest.shared.config import load_settings
from openalex_ingest.shared.solr import commit, write_api_update_to_solr
from openalex_ingest.shared.util import get_logger

MAX_RAW_RECORD_SIZE = 4048576
BYTE2GB = 1073741824 # 1024 * 1024 * 1024

class Collection(str, Enum):
    all = 'all'
    xpac = 'xpac'
    base = 'base'


def name_part(partition: Path):
    update = str(partition.parent.name).replace('updated_date=', '')
    return f'{update}-{partition.stem}'


def with_retry[**P, R](
    logger: logging.Logger,
    attempts: int = 5,
) -> Callable[[Callable[P, R]], Callable[P, R | bool]]:
    retry_decorator = retry(
        stop=stop_after_attempt(attempts),
        wait=wait_exponential(multiplier=60, min=60, max=600),
        retry=retry_if_exception_type((httpx2.HTTPError,)),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        retry_error_callback=lambda _state: False,
    )

    def decorator(func: Callable[P, R]) -> Callable[P, R | bool]:
        # tenacity's `retry` stubs are often loosely typed (`Callable[..., Any]`)
        return cast(Callable[P, R | bool], retry_decorator(func))

    return decorator


def iter_deleted_ids(
    snapshot: Path,
    last_update: str = '2000-01-01',
) -> Iterator[str]:
    """Stream deleted work_ids from deleted_ids.csv.gz for dates after last_update."""
    deleted_path = snapshot / 'data/jsonl/works/deleted_ids.csv.gz'
    if not deleted_path.exists():
        return

    with gzip.open(deleted_path, 'rt', encoding='utf-8', newline='') as f_in:
        reader = csv.DictReader(f_in)
        for row in tqdm.tqdm(reader, desc='Deleting deprecated works by ID'):
            deleted_date = (row.get('deleted_date') or '').strip()
            work_id = (row.get('work_id') or '').strip()
            if not work_id or not deleted_date:
                continue

            if deleted_date < last_update:
                continue

            yield cast(str, strip_url(work_id))


@contextmanager
def open_progress_log(progress_file: Path):
    progress_file.parent.mkdir(parents=True, exist_ok=True)

    with progress_file.open('a', encoding='utf-8') as log:

        def _record_completed(path: Path) -> None:
            log.write(f'{path.resolve()}\n')
            log.flush()

        yield lambda path: _record_completed(path)


def partition_reader(
    snapshot: Path,
    progress: Path,
    last_update: str,
    logger: logging.Logger,
    collection: Collection = Collection.all,
    authorship_limit: int = 50,
    abstract_source: str = 'OpenAlex',
) -> Generator[bytes]:
    partitions = sorted(snapshot.glob('data/jsonl/works/**/part_*.gz'))
    logger.info(f'Looks like there are {len(partitions):,} partitions.')
    partitions = [p for p in partitions if p.parent.name > f'updated_date={last_update}']
    logger.info(f'Looks like there are {len(partitions):,} partitions after filtering for update > {last_update}.')

    prog = tqdm.tqdm(total=len(partitions))
    n_works = 0
    n_added = 0
    with open_progress_log(progress) as mark_done:
        for partition in partitions:
            prog.set_postfix_str(
                f'n_works={n_works:,}, '
                f'n_added={n_added:,}, '
                f'filesize={partition.stat().st_size / BYTE2GB:,.2f}GB, '
                f'partition={"/".join(partition.parts[-2:])}',
            )
            with gzip.open(partition, 'rb') as f_in:
                for line in f_in:
                    n_works += 1
                    # Skip excessively long lines (>= 4MB)
                    if len(line) >= MAX_RAW_RECORD_SIZE:
                        continue
                    work = WorksSchema.model_validate(json.loads(line))
                    if collection == Collection.base and work.is_xpac:
                        continue
                    if collection == Collection.xpac and not work.is_xpac:
                        continue
                    n_added += 1
                    yield json.dumps(translate_work_to_solr(work, source=abstract_source, authorship_limit=authorship_limit))

            # Reached only after the inner loop finishes (not on break/error)
            mark_done(partition)


def update_solr(
    snapshot: Annotated[Path, typer.Option(help='Path to openalex snapshot from S3')],
    config_file: Annotated[Path, typer.Option(help='Path to config file')],
    last_update: Annotated[str, typer.Option(help='')] = '2000-01-01',
    ingest_batchsize: Annotated[int, typer.Option(help='Number of works to post to solr per request')] = 1000,
    delete_batchsize: Annotated[int, typer.Option(help='Number of openalex_ids to delete from solr per request')] = 10000,
    commit_interval: Annotated[int, typer.Option(help='')] = -1,
    collection: Annotated[Collection, typer.Option(help='Which collection to filter')] = Collection.all,
    log_file: Annotated[Path, typer.Option(help='File where we keep track of log')] = Path('ingest.log'),
    progress_file: Annotated[Path, typer.Option(help='File where we keep track of progress')] = Path('ingest-progress.log'),
    loglevel: Annotated[str, typer.Option(help='')] = 'INFO',
) -> None:
    logger = get_logger(loglevel=loglevel, log_file=log_file, logger_name='ingest')
    logging.getLogger('root').setLevel(logging.WARNING)

    logger.info(f'Loading config from {config_file.resolve()}...')
    if not config_file.exists():
        raise AssertionError(f'Config file does not exist at {config_file.resolve()}!')

    config = load_settings(config_file)
    logger.info(f'Will use solr collection at: {config.OPENALEX.solr_url}')
    logger.info(
        'Please ensure you synced the snapshot via\n'
        '   $  aws s3 sync "s3://openalex/data/jsonl/works" "openalex-snapshot/data/jsonl/works" --no-sign-request --delete',
    )
    base_url = f'{config.OPENALEX.SOLR_ENDPOINT}/api/collections/{config.OPENALEX.SOLR_COLLECTION}/update/json'

    @with_retry(logger=logger)
    def _write_solr(
        add_works: Iterable[bytes] | None = None,
        delete_ids: Iterable[str] | None = None,
        commit_now: bool = False,
        timeout: int = 240,
    ) -> bool:
        if add_works:
            content = b'\n'.join(add_works).decode()
        elif delete_ids:
            content = json.dumps({'delete': delete_ids})
        else:
            raise RuntimeError('Missing data')
        params = {'commit': 'true'} if commit_now else None

        res = httpx2.post(
            url=base_url,  # ?overwrite=true',
            # auth=config.OPENALEX.auth,
            content=content,
            params=params,
            timeout=timeout,
            headers={'Content-Type': 'application/json'},
        )
        res.raise_for_status()
        return True

    n_total = 0
    n_failed = 0
    n_uncommited = 0
    write_api_update_to_solr
    
    n_kept = 0
    for batch in batched(
        partition_reader(
            snapshot=snapshot,
            progress=progress_file,
            last_update=last_update,
            logger=logger,
            collection=collection,
            authorship_limit=50,
            abstract_source='OpenAlex',
        ),
        ingest_batchsize,
        strict=False,
    ):
        ok = _write_solr(add_works=batch, commit_now=False)
        num_batch_works = len(batch)
        n_total += num_batch_works
        if ok:
            n_uncommited += num_batch_works
        else:
            n_failed += num_batch_works

        if (commit_interval > 0) and (n_uncommited >= commit_interval):
            commit(config.OPENALEX)
            n_uncommited = 0
    commit(config.OPENALEX)

    logger.info('Finished loading partitions!')
    logger.info(f'Kept existing abstracts for {n_kept:,} updated works that arrived without one.')

    n_deletable = 0
    n_deleted = 0
    n_failed = 0
    for batch in batched(iter_deleted_ids(snapshot=snapshot, last_update=last_update), delete_batchsize, strict=False):
        ok = _write_solr(delete_ids=batch, commit_now=True)
        count = len(batch)
        n_deletable += count
        if ok:
            n_deleted += count
        else:
            n_failed += count
    logger.info(f'Deleted {n_deleted:,} works from solr (requested {n_deletable:,}; failed deletion for {n_failed:,})')

    logger.info('Update complete!')


if __name__ == '__main__':
    typer.run(update_solr)
