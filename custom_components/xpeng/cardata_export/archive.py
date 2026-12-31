"""Every export signal, kept at one row per minute per dataset.

The trip and charge parsers read a handful of columns and throw the rest away,
which is right for the panel but loses doors, windows, motor temperatures,
accelerations and steering. This module keeps **all** of them, downsampled: the
first row of every minute of each of the three datasets, as the original row.

Why one minute and not 1 Hz: the measured month is 526 MB of CSV and 2.3 million
rows per dataset. At one row a minute the same month is around 36 MB of JSON,
still answers "what were the tyre pressures on that drive?" and keeps the import
to a single streaming pass per dataset. The ZIP itself is retained anyway, so a
question this archive cannot answer can be taken back to the raw file.

Rows are stored verbatim (every CSV column), because a future panel improvement
should not need a re-import to read a field that was already on disk.
"""
from __future__ import annotations

import csv
import io
import zipfile
from typing import Iterator

from .isotime import read_epoch

#: Dataset marker -> short name used in the store.
DATASETS: dict[str, str] = {
    "driving_operation": "operation",
    "driving_power_energy": "power",
    "driving_status": "status",
}

#: Seconds between kept rows. One minute matches the archived claim in the docs.
SAMPLE_INTERVAL_SECONDS = 60


def _members(source: zipfile.ZipFile, marker: str) -> list[zipfile.ZipInfo]:
    return [
        info
        for info in source.infolist()
        if marker in info.filename and not info.is_dir()
    ]


def _dataset_rows(
    source: zipfile.ZipFile, marker: str, cutoff: int | None
) -> list[tuple[int, dict[str, str]]]:
    """First row of every minute, sorted, across all split members."""
    kept: dict[int, tuple[int, dict[str, str]]] = {}
    for info in _members(source, marker):
        with source.open(info) as handle:
            reader = csv.DictReader(
                io.TextIOWrapper(handle, "utf-8-sig", errors="replace")
            )
            for row in reader:
                ts = read_epoch(row.get("timer"))
                if ts is None:
                    continue
                if cutoff is not None and ts >= cutoff:
                    continue
                bucket = ts // SAMPLE_INTERVAL_SECONDS
                if bucket in kept:
                    continue
                kept[bucket] = (ts, row)
    return [kept[bucket] for bucket in sorted(kept)]


def iter_archive_samples(
    source: zipfile.ZipFile, cutoff: int | None = None
) -> Iterator[tuple[str, int, dict[str, str]]]:
    """Yield ``(dataset, ts, row)`` for every dataset, in time order per set."""
    for marker, name in DATASETS.items():
        for ts, row in _dataset_rows(source, marker, cutoff):
            yield name, ts, row


def parse_archive(path: str, cutoff: int | None = None):
    """Same, from a file path. The importer walks this iterator in batches."""
    with zipfile.ZipFile(path) as source:
        yield from iter_archive_samples(source, cutoff)


def archive_row_count(path: str, cutoff: int | None = None) -> int:
    """Cheap count for tests and for a dry run."""
    return sum(1 for _ in parse_archive(path, cutoff))


def export_vins(path: str) -> set[str]:
    """Every source VIN in the export's three driving datasets (issue #68).

    The importer may write an archive's rows under a vehicle only when every
    row names that car. This reads only the ``vin`` column of each member, not
    the session parsers, so a VIN that appears in one dataset (the status
    archive for example) is still seen. Returns the distinct non-empty VINs;
    raises ``ValueError`` when there is no driving dataset, a member has no
    ``vin`` column, or a row has no VIN - an archive that cannot be tied to a
    car is not assumed to belong to the selected one.
    """
    vins: set[str] = set()
    found = False
    with zipfile.ZipFile(path) as source:
        for marker in DATASETS:
            for info in _members(source, marker):
                found = True
                with source.open(info) as handle:
                    reader = csv.reader(
                        io.TextIOWrapper(handle, "utf-8-sig", errors="replace")
                    )
                    header = next(reader, None)
                    if not header:
                        continue
                    names = [name.strip().lower() for name in header]
                    if "vin" not in names:
                        raise ValueError(f"{info.filename} has no vin column")
                    index = names.index("vin")
                    for row in reader:
                        value = row[index].strip() if index < len(row) else ""
                        if not value:
                            raise ValueError(f"{info.filename} has a row with no VIN")
                        vins.add(value)
    if not found:
        raise ValueError("the export has no driving dataset")
    if not vins:
        raise ValueError("the export has no VIN to verify")
    return vins
