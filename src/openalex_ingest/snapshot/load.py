import gzip
import logging
from enum import Enum
from pathlib import Path
from time import sleep

import tqdm
import httpx2 as httpx
import typer
import orjson as json

from nacsos_data.models.openalex import WorksSchema
from nacsos_data.util import batched
from typing_extensions import Annotated
from nacsos_data.util.academic.apis.openalex import translate_work_to_solr
from openalex_ingest.shared.config import load_settings
from openalex_ingest.shared.solr import commit
from openalex_ingest.shared.util import get_logger


class Collection(str, Enum):
    all = 'all'
    xpac = 'xpac'
    base = 'base'


def name_part(partition: Path):
    update = str(partition.parent.name).replace('updated_date=', '')
    return f'{update}-{partition.stem}'


def update_solr(
    snapshot: Annotated[Path, typer.Option(help='Path to openalex snapshot from S3')],
    config_file: Annotated[Path, typer.Option(help='Path to config file')],
    skip_n_partitions: Annotated[int, typer.Option(help='')] = 0,
    filter_since: Annotated[str, typer.Option(help='')] = '2000-01-01',
    post_batchsize: Annotated[int, typer.Option(help='')] = 1000,
    read_batchsize: Annotated[int, typer.Option(help='')] = 50000,
    commit_interval: Annotated[int, typer.Option(help='')] = -1,
    max_retry: Annotated[int, typer.Option(help='')] = 10,
    collection: Annotated[Collection, typer.Option(help='Which collection to filter')] = Collection.all,
    log_file: Annotated[Path, typer.Option(help='File where we keep track of log')] = Path('ingest.log'),
    progress_file: Annotated[Path, typer.Option(help='File where we keep track of progress')] = Path('ingest-progress.log'),
    loglevel: Annotated[str, typer.Option(help='')] = 'INFO',
) -> None:
    logger = get_logger(loglevel=loglevel, log_file=log_file, logger_name='ingest')

    logger.info(f'Loading config from {config_file.resolve()}...')
    if not config_file.exists():
        raise AssertionError(f'Config file does not exist at {config_file.resolve()}!')
    config = load_settings(config_file)
    logger.info(f'Will use solr collection at: {config.OPENALEX.solr_url}')

    logger.info(
        'Please ensure you synced the snapshot via\n   $  aws s3 sync "s3://openalex/data/jsonl/works" "openalex-snapshot/data/jsonl/works" --no-sign-request --delete',
    )

    partitions = sorted(snapshot.glob('data/jsonl/works/**/*.gz'))
    logger.info(f'Looks like there are {len(partitions):,} partitions.')
    partitions = [p for p in partitions if p.parent.name >= f'updated_date={filter_since}']
    logger.info(f'Looks like there are {len(partitions):,} partitions after filtering for update >= {filter_since}.')
    partitions = partitions[skip_n_partitions:]
    logger.info(f'Looks like there are {len(partitions):,} partitions after skipping the next {skip_n_partitions}.')

    logging.getLogger('root').setLevel(logging.WARNING)

    progress = tqdm.tqdm(total=len(partitions))

    n_total = 0
    n_failed = 0
    n_uncommited = 0

    for pi, partition in enumerate(partitions, 1):
        progress.set_postfix_str(
            f'total={n_total:,}, '
            f'failed={n_failed:,}, '
            f'filesize={partition.stat().st_size / 1024 / 1024 / 1024:,.2f}GB, '
            f'partition={"/".join(partition.parts[-2:])}',
        )

        with gzip.open(partition, 'rb') as f_in, progress_file.open(mode='a') as f_progress:
            n_read = 0
            n_posted = 0
            progress.set_description_str(f'READ ({pi:,} | -- | --)')

            for _bi, batch in enumerate(batched(f_in, batch_size=read_batchsize)):
                # Parse lines in this batch (set of lines from file) but skip excessively long lines (>= 1MB)
                works = [WorksSchema.model_validate(json.loads(line)) for line in batch if len(line) < 1048576]
                n_read += len(works)
                works = [
                    json.dumps(translate_work_to_solr(work, source='OpenAlex', authorship_limit=50))
                    for work in works
                    if (
                        collection == Collection.all or (collection == Collection.base and not work.is_xpac) or (collection == Collection.xpac and work.is_xpac)
                    )
                ]
                n_total += len(works)
                n_uncommited += len(works)

                progress.set_description_str(f'POST ({pi:,} | {n_read:,} | {n_posted:,})')

                for post_works in batched(works, batch_size=post_batchsize):
                    for retry in range(max_retry):
                        try:
                            res = httpx.post(
                                f'{config.OPENALEX.SOLR_ENDPOINT}/api/collections/{config.OPENALEX.SOLR_COLLECTION}/update/json',  # ?overwrite=true',
                                data=b'\n'.join(post_works).decode(),
                                auth=config.OPENALEX.auth,
                                timeout=240,
                                headers={'Content-Type': 'application/json'},
                            )
                            res.raise_for_status()
                            n_posted += len(post_works)
                            progress.set_description_str(f'POST ({pi:,} | {n_read:,} | {n_posted:,})')
                            break
                        except (Exception, httpx.WriteTimeout, httpx.ReadTimeout, httpx.HTTPError, httpx.HTTPStatusError) as e:
                            if retry < (max_retry - 1):
                                logger.error(e)
                                logger.warning(f'Will try again in {retry * 60} seconds...')
                                sleep(retry * 60)
                            else:
                                n_failed += len(post_works)
                                # raise e

                    if (commit_interval > 0) and (n_uncommited >= commit_interval):
                        commit(config.OPENALEX)
                        n_uncommited = 0

                progress.set_description_str(f'READ ({pi:,} | {n_read:,} | {n_posted:,})')
            f_progress.write(
                f'{pi:,}'
                f' | partition={"/".join(partition.parts[-2:])}'
                f' | filesize={partition.stat().st_size / 1024 / 1024 / 1024:,.2f}GB'
                f' | read={n_read:,}'
                f' | postred={n_posted:,}'
                f' | total={n_total:,}'
                f' | failed={n_failed:,}\n'
            )

        progress.update()

    commit(config.OPENALEX)

    logger.info('Finished loading partitions!')


if __name__ == '__main__':
    typer.run(update_solr)
