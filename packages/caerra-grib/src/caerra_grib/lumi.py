import functools
import multiprocessing as mp
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import click
import earthkit.data as ekd
import numpy as np
from caerra_utils.prepare import Domain

VARIABLES_WITH_PERCENT_UNIT = ("2r", "tcc")
VARIABLES_WITH_ZERO_LOWER_BOUND = ("10fg", "tciwv")


# Filename pattern for the inference files
# The whole path is .../domain/grib/YYYY/YYYY-mm_nXX.grib2
PATTERN = re.compile(r"\d+-\d+_n(\d+).grib2")

# Values for the productDefinitionTemplateNumber variable
# that we need to set when we have a "control" member.
# We arbitrarily chose member 0.
TEMPLATE_AN = 0
TEMPLATE_FC = 8


# Wrapper around ekd.Field that stores only the attributes we need
class Field:
    def __init__(self, field: ekd.Field):
        self.field = field
        self.values = field.values
        # Valid datetime returns the base+step for forecasts,
        # so they are aligned with the analysis
        self.time: datetime = field.time.valid_datetime()
        self.date = self.time.date()

        name, _type, level = field.metadata(("shortName", "type", "levtype"))

        self.name = name
        self.type = _type
        self.level = level

    def set(self, values: dict):
        updated = self.field.set(values)
        self.field = updated


def write_fields(
    fields: list[Field],
    outdir: Path,
    temperature: list[Field],
    domain: Domain,
    member: str,
):
    # scripts/mars/archive.sh expects the format: .../YYYY-mm-dd/split
    outdir /= "split"
    outdir.mkdir(parents=True, exist_ok=True)

    stem = f"{domain}_m{member}"

    surface_analysis = outdir / f"{stem}_sfc_an.grib2"
    surface_forecast = outdir / f"{stem}_sfc_fc.grib2"
    height_level = outdir / f"{stem}_hl_an.grib2"
    forecast_prev = outdir / f"{stem}_sfc_fc_prev.grib2"

    temp_iter = iter(temperature)
    curr_temp = next(temp_iter)

    with (
        ekd.create_target("file", surface_forecast) as sfc_fc,
        ekd.create_target("file", surface_analysis) as sfc_an,
        ekd.create_target("file", height_level) as hl_an,
        ekd.create_target("file", forecast_prev) as fc_prev,
    ):
        for field in fields:
            # NOTE: fields are chronologically sorted
            if field.time > curr_temp.time:
                curr_temp = next(temp_iter)

            # Switch from Physical to ML suite
            update = {"metadata.suiteName": domain.suite_name()}

            if field.name in VARIABLES_WITH_PERCENT_UNIT:
                values = np.clip(field.values, 0.0, 100.0)
                update["values"] = values
            elif field.name in VARIABLES_WITH_ZERO_LOWER_BOUND:
                values = np.maximum(field.values, 0.0)
                update["values"] = values
            elif field.name == "mn2t":
                values = np.minimum(field.values, curr_temp.values)
                update["values"] = values
            elif field.name == "mx2t":
                values = np.maximum(field.values, curr_temp.values)
                update["values"] = values

            if field.type == "an":
                update["metadata.significanceOfReferenceTime"] = 0

                if member == "00":
                    update["metadata.productDefinitionTemplateNumber"] = TEMPLATE_AN

                out = hl_an if field.level == "hl" else sfc_an
            else:
                # surface forecast fields
                if member == "00":
                    update["metadata.productDefinitionTemplateNumber"] = TEMPLATE_FC

                # NOTE: here we check the forecast valid time
                #       00 == 21 (from previous day) + 3 hours
                out = fc_prev if field.time.hour == 00 else sfc_fc

            field.set(update)
            out.write(field.field)


# We have 1 year data, separated in 12 * n_members files
# This function takes a single month/single member file, YYYY-mm_n(memmber).grib2
# and splits it into dayly outputs (4 files per day, as required by `scripts/mars/archive.sh`)
def split_by_day(domain: Domain, member: str, file: Path, outdir: Path):
    fields = ekd.from_source("file", str(file), stream=True).to_fieldlist()

    curr_date = None
    outfields = []
    temps = []

    # Need to copy it here because the loop modifies it
    outdir_ = outdir
    for ekdfield in fields:
        field = Field(ekdfield)

        if curr_date is None or field.date > curr_date:
            if len(outfields) > 0:
                print(f"Saving {len(outfields)} fields for {curr_date} ({member=})")
                write_fields(outfields, outdir_, temps, domain, member)
                outfields = []
                temps = []

            curr_date = field.date
            outdir_ = outdir / curr_date.isoformat()

        if field.name == "2t":
            temps.append(field)

        outfields.append(field)

    if len(outfields) > 0:
        print(f"Saving {len(outfields)} fields for time = {curr_date}")
        write_fields(outfields, outdir_, temps, domain, member)


def download_from_lumi(
    domain: Domain, year: int, dst: Path, pattern: str | None, ncpus: int
) -> Path:
    src = f"prod-inference/{domain}/grib/{year}"
    print(f"Downloading from LUMI: {src}")

    cmd = [
        "rclone",
        "copy",
        f"lumi:465002917:{src}/",
        f"{dst}/",
        "--checkers",
        f"{ncpus}",
        "--transfers",
        f"{ncpus}",
        "--stats-one-line",
        "--stats-log-level",
        "NOTICE",
        "--stats",
        "10s",
    ]

    if pattern is not None:
        print(f"Using include pattern: {pattern}")
        include = ["--include", f'"{pattern}"']
    else:
        include = []

    log = f"$CAERRA_LOGS/lumi-download-{domain}-{year}.log"
    cmd.extend(include + ["&>", log])

    subprocess.run(" ".join(cmd), check=True, shell=True)
    return dst


def archive(domain: Domain, member: str, target: Path, log: str, database: str):
    cmd = (
        "../../scripts/mars/archive.sh",
        f"{target}",
        "--domain",
        f"{domain}",
        "--member",
        member,
        "--db",
        database,
        "&>",
        log,
    )
    result = subprocess.run(" ".join(cmd), shell=True, check=False, capture_output=True)

    if result.returncode != 0:
        print(f"Archiving failed: check {log}", file=sys.stderr)
        sys.exit(1)


def parse_filename(file: Path) -> str:
    match = PATTERN.match(file.name)
    if match is None:
        raise ValueError("Invalid file name:", file)

    member = match.group(1)
    return f"{member:0>2}"


def process(
    file: Path, domain: Domain, outdir: Path, archive_only: bool, database: str
):
    print(f"Processing file {file}")
    member = parse_filename(file)

    outdir /= file.with_suffix("").name
    if not archive_only:
        split_by_day(domain, member, file, outdir)

    for target in outdir.iterdir():
        print(f"Archiving {target} ({member=})")
        log = f"$CAERRA_LOGS/lumi-archive-{domain}-{outdir.name}.log"
        archive(domain, member, target, log, database)


# 1) download 1 year (by month/member)
# 2) split month into days
# 3) archive by day/domain/member
# 4) delete year
# NOTE: 1 year = 12 months * 11 members = 132 files
@click.command()
@click.argument("year", type=int, help="Year to process")
@click.argument("domain", type=Domain, help="Domain to process")
@click.option(
    "--download/--no-download",
    default=True,
    help="Whether to download or not the data from LUMI with rclone",
)
@click.option(
    "--include",
    type=str,
    default=None,
    help="Include filter for rclone, when downloading data",
)
@click.option(
    "--workers",
    type=int,
    default=None,
    help="Number of workers used to process the data",
)
@click.option(
    "--archive-only",
    is_flag=True,
    default=False,
    help="Whether to only archive data without splitting it",
)
@click.option(
    "--db",
    "database",
    default="scratch",
    type=click.Choice(("prod", "scratch")),
    help="Which mars database to archive to",
)
def main(
    domain: Domain,
    year: int,
    download: bool,
    archive_only: bool,
    include: str | None,
    workers: int | None,
    database: str,
):
    lumi = Path(os.path.expandvars("$SCRATCH/lumi"))
    dst = lumi / domain / str(year)
    ncpus = len(os.sched_getaffinity(0))

    print(f"Downloading to: {dst}")
    print(f"CPU affinity set to: {ncpus}")

    if download:
        download_from_lumi(domain, year, dst, include, ncpus)
    else:
        print("Skipping download from LUMI")

    if workers is None:
        workers = ncpus

    outdir = lumi / domain / "outputs"
    with mp.Pool(workers) as pool:
        pool.map(
            functools.partial(
                process,
                domain=domain,
                outdir=outdir,
                archive_only=archive_only,
                database=database,
            ),
            dst.iterdir(),
        )
