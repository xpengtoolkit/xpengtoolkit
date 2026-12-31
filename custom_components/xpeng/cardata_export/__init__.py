"""The XPENG Data Act export pipeline, vendored from EVConduit.

XPENG documents none of this file's values, so every rule here comes from a
measured month of one G6: current is negative into the pack, charging is
``ldcu_chrgpwr`` rather than the sign of the current, CAN sentinels are absence,
gear 4 is Park, and the odometer only ticks in whole kilometres. The reasoning
and the measurements live in EVConduit's ``docs/xpeng-data-export.md``; this
package is the same code with its imports made local so the integration can
parse a ZIP with the standard library alone.

Modules:
    isotime     - `timer` -> epoch seconds, with implausible dates refused
    model_codes - OEM project code -> model name
    parse       - charging sessions from driving_power_energy
    trips       - drives with energy from driving_operation
    archive     - every column of all three datasets at one row per minute
"""

from .archive import export_vins, iter_archive_samples, parse_archive
from .parse import ChargingSession, parse_export, parse_export_bytes
from .trips import Trip, parse_trips, parse_trips_bytes

__all__ = [
    "ChargingSession",
    "Trip",
    "parse_export",
    "parse_export_bytes",
    "parse_trips",
    "parse_trips_bytes",
    "iter_archive_samples",
    "parse_archive",
    "export_vins",
]
