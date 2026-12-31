#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The XPENG Data charts: round axes with units, time placement, tooltips.

The chart functions are plain string builders inside the panel bundle, so they
are run in Node with a hook added before the element is registered. Skipped
where Node is not installed.

    python3 tests/test_cardata_charts.py
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PANEL_JS = ROOT / "custom_components" / "xpeng" / "www" / "cardata-panel.js"
NODE = shutil.which("node")

HARNESS = r"""
const vm = require("node:vm");
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const hook = "globalThis.api = { niceScale, timeTicks, areaChart, barChart, lineChart, charts: () => charts };\n";
const source = input.source.replace("  if (!customElements.get(", hook + "  if (!customElements.get(");
const context = {
  HTMLElement: class {}, customElements: { get() {}, define() {} },
  window: { innerWidth: input.width || 1200 }, Intl,
};
vm.runInNewContext(source, context);
process.stdout.write(JSON.stringify(vm.runInNewContext(`(() => { ${input.script} })()`, context)));
"""


@unittest.skipUnless(NODE, "Node is not installed")
class ChartTests(unittest.TestCase):
    def run_js(self, script: str, width: int = 1200):
        result = subprocess.run(
            [NODE, "-e", HARNESS],
            input=json.dumps({
                "source": PANEL_JS.read_text(encoding="utf-8"), "script": script, "width": width,
            }),
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_the_scale_is_round_and_covers_the_maximum(self):
        maxima = [0, 0.07, 0.3, 1, 2.4, 7.4, 11, 54.9, 100, 148, 278, 1234]
        scales = self.run_js(f"return {json.dumps(maxima)}.map((max) => api.niceScale(max));")
        for maximum, scale in zip(maxima, scales):
            with self.subTest(maximum=maximum):
                self.assertGreaterEqual(scale["top"] * 1.000001, maximum)
                self.assertTrue(3 <= len(scale["values"]) - 1 <= 5, scale)
                self.assertEqual(scale["values"][0], 0)
                # The printed label is the exact position of its line.
                for value in scale["values"]:
                    self.assertAlmostEqual(round(value, scale["digits"]), value, places=9)

    def test_every_axis_label_carries_the_unit(self):
        html = self.run_js(
            'return api.areaChart([{day: "2026-12-25", distance_km: 103, trips: 2},'
            ' {day: "2026-12-26", distance_km: 278, trips: 1}]);'
        )
        for label in ("0 km", "100 km", "200 km", "300 km"):
            self.assertIn(f">{label}</text>", html)

    def test_the_power_curve_is_placed_by_time(self):
        """A ten-minute hole is ten times as wide as a one-minute step."""
        xs = self.run_js(
            "api.lineChart([{ts: 1000, power_kw: 7}, {ts: 1060, power_kw: 7}, {ts: 1660, power_kw: 6}]);"
            "return api.charts()[0].points.map((point) => point[0]);"
        )
        self.assertAlmostEqual((xs[2] - xs[1]) / (xs[1] - xs[0]), 10, places=6)

    def test_time_ticks_are_few_and_inside_the_charge(self):
        first = 1798250640
        for hours in (0.1, 0.5, 2, 8, 30):
            last = first + int(hours * 3600)
            ticks = self.run_js(f"return api.timeTicks({first}, {last}, 9);")
            with self.subTest(hours=hours):
                self.assertTrue(2 <= len(ticks) <= 9, ticks)
                self.assertTrue(all(first <= tick <= last and tick % 60 == 0 for tick in ticks))

    def test_tooltips_give_the_value_and_its_context(self):
        tips = self.run_js(
            'api.areaChart([{day: "2026-12-26", distance_km: 278, trips: 2}]);'
            'api.barChart([{day: "2026-12-26", charge_kwh: 54.9, charges: 1}]);'
            "api.lineChart([{ts: 1000, power_kw: 7.1, soc: 61}, {ts: 1060, power_kw: 7, soc: null}]);"
            "return api.charts().map((chart) => chart.tip(0));"
        )
        self.assertRegex(tips[0][0], r"^278[.,]0 km$")
        self.assertIn("· 2 trips", tips[0][1])
        self.assertRegex(tips[1][0], r"^54[.,]9 kWh$")
        self.assertIn("· 1 charge", tips[1][1])
        self.assertRegex(tips[2][0], r"^7[.,]1 kW$")
        self.assertIn("· 61%", tips[2][1])

    def test_a_phone_gets_a_narrower_drawing(self):
        script = 'return api.barChart([{day: "2026-12-26", charge_kwh: 5}]);'
        self.assertIn('viewBox="0 0 760 ', self.run_js(script))
        self.assertIn('viewBox="0 0 400 ', self.run_js(script, width=390))


if __name__ == "__main__":
    unittest.main(verbosity=2)
