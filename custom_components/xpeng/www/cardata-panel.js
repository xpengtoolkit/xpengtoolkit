/* XPENG Data — local datastore panel for the xpengtk integration.
 *
 * One custom element, no build step, no framework: the panel is a view over
 * /api/xpeng/cardata/* and every number in it comes from the integration's
 * SQLite store. Styling follows the xpengcardata app (indigo accent, rounded
 * cards, muted labels) but uses Home Assistant's own background where it can,
 * so it does not fight the theme.
 */
(() => {
  const ENDPOINT = "xpeng/cardata";

  // Basemap. Esri's street tiles: no key, and they answer whatever user agent a
  // panel or an app's WebView sends. openstreetmap.org's own tile server does
  // not: it answers non-browser clients with a 403 "Access blocked - not
  // following tile usage policy" tile (reported 2026-12-13 on the route page),
  // which is their policy working as intended - the volunteer servers are not
  // for apps. This is the panel's only network dependency; point TILE_URL at
  // another raster source to change it ({z}/{y}/{x} order here, not {z}/{x}/{y}).
  const TILE_URL =
    "https://server.arcgisonline.com/ArcGIS/rest/services/" +
    "World_Street_Map/MapServer/tile/{z}/{y}/{x}";
  const TILE_ATTRIBUTION =
    'Tiles &copy; <a href="https://www.esri.com/">Esri</a> &mdash; Esri, HERE, ' +
    'Garmin, &copy; <a href="https://www.openstreetmap.org/copyright">' +
    'OpenStreetMap</a> contributors';

  const TABS = [
    ["overview", "Overview"],
    ["trips", "Trips"],
    ["charging", "Charging"],
    ["battery", "Battery"],
    ["parked", "Parked"],
    ["reports", "Reports"],
    ["import", "Backfill"],
  ];

  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));

  const num = (value, digits = 0) => {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return "–";
    return Number(value).toLocaleString(undefined, {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  };

  const duration = (seconds) => {
    const total = Math.max(0, Math.round(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.round((total % 3600) / 60);
    if (hours && minutes) return `${hours}h ${minutes}m`;
    if (hours) return `${hours}h`;
    return `${minutes}m`;
  };

  const stamp = (epoch) => {
    if (!epoch) return "–";
    const date = new Date(epoch * 1000);
    return date.toLocaleString(undefined, {
      weekday: "short", day: "numeric", month: "short",
      hour: "2-digit", minute: "2-digit",
    });
  };

  const dayLabel = (iso) => {
    const date = new Date(`${iso}T00:00:00`);
    return date.toLocaleDateString(undefined, { day: "numeric", month: "short" });
  };

  const ago = (epoch) => {
    if (!epoch) return "never";
    const seconds = Math.max(0, Math.round(Date.now() / 1000 - epoch));
    if (seconds < 90) return "just now";
    if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
    if (seconds < 86400) return `${Math.round(seconds / 3600)} h ago`;
    return `${Math.round(seconds / 86400)} d ago`;
  };

  const missing = (value) => value === null || value === undefined;

  const money = (value, currency) =>
    value === null || value === undefined ? null : `${currency || ""} ${num(value, 2)}`.trim();

  /* ── charts ─────────────────────────────────────────────── */

  function areaChart(rows, { height = 170, key = "distance_km", label = "km" } = {}) {
    if (!rows.length) return `<div class="empty">No data in this period.</div>`;
    const width = 760, padX = 6, padTop = 14, padBottom = 20;
    const max = Math.max(...rows.map((row) => Number(row[key]) || 0), 1);
    const step = rows.length > 1 ? (width - padX * 2) / (rows.length - 1) : 0;
    const points = rows.map((row, index) => {
      const value = Number(row[key]) || 0;
      return [
        padX + index * step,
        height - padBottom - (value / max) * (height - padTop - padBottom),
      ];
    });
    const line = points.map((point, index) => `${index ? "L" : "M"}${point[0].toFixed(1)},${point[1].toFixed(1)}`).join(" ");
    const area = `${line} L${points[points.length - 1][0].toFixed(1)},${height - padBottom} L${padX},${height - padBottom} Z`;
    const grid = [0.25, 0.5, 0.75].map((fraction) => {
      const y = padTop + fraction * (height - padTop - padBottom);
      return `<line x1="${padX}" y1="${y}" x2="${width - padX}" y2="${y}" class="grid"/>`;
    }).join("");
    const ticks = [0, Math.floor(rows.length / 2), rows.length - 1]
      .filter((value, index, list) => list.indexOf(value) === index)
      .map((index) => {
        const point = points[index];
        return `<text x="${point[0].toFixed(1)}" y="${height - 4}" class="axis" text-anchor="${index === 0 ? "start" : index === rows.length - 1 ? "end" : "middle"}">${esc(dayLabel(rows[index].day))}</text>`;
      }).join("");
    return `
      <svg viewBox="0 0 ${width} ${height}" class="chart" role="img" aria-label="${esc(label)} over time">
        <defs>
          <linearGradient id="fill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="var(--xc-primary)" stop-opacity=".28"/>
            <stop offset="100%" stop-color="var(--xc-primary)" stop-opacity="0"/>
          </linearGradient>
        </defs>
        ${grid}
        <path d="${area}" fill="url(#fill)"/>
        <path d="${line}" fill="none" stroke="var(--xc-primary)" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>
        <text x="${padX}" y="10" class="axis">${esc(num(max, 0))} ${esc(label)}</text>
        ${ticks}
      </svg>`;
  }

  function barChart(rows, { height = 150, key = "charge_kwh", label = "kWh" } = {}) {
    if (!rows.length) return `<div class="empty">No data in this period.</div>`;
    const width = 760, padX = 6, padTop = 14, padBottom = 20;
    const max = Math.max(...rows.map((row) => Number(row[key]) || 0), 1);
    const slot = (width - padX * 2) / rows.length;
    const barWidth = Math.max(2, Math.min(18, slot * 0.62));
    const bars = rows.map((row, index) => {
      const value = Number(row[key]) || 0;
      const barHeight = (value / max) * (height - padTop - padBottom);
      const x = padX + index * slot + (slot - barWidth) / 2;
      const y = height - padBottom - barHeight;
      return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barWidth.toFixed(1)}" height="${Math.max(barHeight, value > 0 ? 1.5 : 0).toFixed(1)}" rx="2" class="bar"><title>${esc(dayLabel(row.day))}: ${esc(num(value, 1))} ${esc(label)}</title></rect>`;
    }).join("");
    const ticks = [0, Math.floor(rows.length / 2), rows.length - 1]
      .filter((value, index, list) => list.indexOf(value) === index)
      .map((index) => {
        const x = padX + index * slot + slot / 2;
        return `<text x="${x.toFixed(1)}" y="${height - 4}" class="axis" text-anchor="${index === 0 ? "start" : index === rows.length - 1 ? "end" : "middle"}">${esc(dayLabel(rows[index].day))}</text>`;
      }).join("");
    return `
      <svg viewBox="0 0 ${width} ${height}" class="chart" role="img" aria-label="${esc(label)} per day">
        <line x1="${padX}" y1="${height - padBottom}" x2="${width - padX}" y2="${height - padBottom}" class="grid"/>
        ${bars}
        <text x="${padX}" y="10" class="axis">${esc(num(max, 0))} ${esc(label)}</text>
        ${ticks}
      </svg>`;
  }

  function trackMap(points) {
    if (!points || points.length < 2) {
      return `<div class="empty">This trip has no GPS track. The car did not report a position while it was sampled.</div>`;
    }
    const width = 760, height = 320, pad = 22;
    const lats = points.map((point) => Number(point.lat));
    const lons = points.map((point) => Number(point.lon));
    const minLat = Math.min(...lats), maxLat = Math.max(...lats);
    const minLon = Math.min(...lons), maxLon = Math.max(...lons);
    // One uniform scale for both axes: stretching each to fill the box turns a
    // straight road into a diagonal and makes a short trip look like a detour.
    const midLat = (minLat + maxLat) / 2;
    const latSpan = Math.max(maxLat - minLat, 1e-5);
    const lonSpan = Math.max((maxLon - minLon) * Math.cos(midLat * Math.PI / 180), 1e-5);
    const scale = Math.min((width - pad * 2) / lonSpan, (height - pad * 2) / latSpan);
    const offsetX = (width - lonSpan * scale) / 2;
    const offsetY = (height - latSpan * scale) / 2;
    const cos = Math.cos(midLat * Math.PI / 180) || 1;
    const x = (lon) => offsetX + (lon - minLon) * cos * scale;
    const y = (lat) => height - offsetY - (lat - minLat) * scale;
    const path = points.map((point, index) => `${index ? "L" : "M"}${x(Number(point.lon)).toFixed(1)},${y(Number(point.lat)).toFixed(1)}`).join(" ");
    const first = points[0], last = points[points.length - 1];
    return `
      <svg viewBox="0 0 ${width} ${height}" class="chart map" role="img" aria-label="Trip route">
        ${[0.2, 0.4, 0.6, 0.8].map((f) => `<line x1="${pad}" y1="${pad + f * (height - pad * 2)}" x2="${width - pad}" y2="${pad + f * (height - pad * 2)}" class="grid"/>`).join("")}
        <path d="${path}" fill="none" stroke="var(--xc-primary)" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/>
        <circle cx="${x(Number(first.lon)).toFixed(1)}" cy="${y(Number(first.lat)).toFixed(1)}" r="6" class="start"/>
        <circle cx="${x(Number(last.lon)).toFixed(1)}" cy="${y(Number(last.lat)).toFixed(1)}" r="6" class="end"/>
      </svg>
      <div class="map-legend"><span><i class="dot start"></i>Start</span><span><i class="dot end"></i>End</span><span class="muted">${points.length} position${points.length === 1 ? "" : "s"}</span></div>`;
  }

  function lineChart(points, { height = 200, valueKey = "power_kw", label = "kW" } = {}) {
    const usable = (points || []).filter((point) =>
      point[valueKey] !== null && point[valueKey] !== undefined
      && Number.isFinite(Number(point[valueKey])));
    if (usable.length < 2) return `<div class="empty">Not enough samples for a curve.</div>`;
    const width = 760, padX = 6, padTop = 16, padBottom = 18;
    const max = Math.max(...usable.map((point) => Number(point[valueKey])), 1);
    const step = (width - padX * 2) / (usable.length - 1);
    const coords = usable.map((point, index) => [
      padX + index * step,
      height - padBottom - (Number(point[valueKey]) / max) * (height - padTop - padBottom),
    ]);
    const line = coords.map((point, index) => `${index ? "L" : "M"}${point[0].toFixed(1)},${point[1].toFixed(1)}`).join(" ");
    return `
      <svg viewBox="0 0 ${width} ${height}" class="chart" role="img" aria-label="${esc(label)} curve">
        <line x1="${padX}" y1="${height - padBottom}" x2="${width - padX}" y2="${height - padBottom}" class="grid"/>
        <path d="${line}" fill="none" stroke="var(--xc-primary)" stroke-width="2.4" stroke-linejoin="round"/>
        <text x="${padX}" y="12" class="axis">${esc(num(max, 0))} ${esc(label)}</text>
      </svg>`;
  }

  /* ── small pieces ───────────────────────────────────────── */

  const kpi = (label, value, unit, note) => `
    <div class="kpi">
      <div class="kpi-label">${esc(label)}</div>
      <div class="kpi-value">${value}<span class="kpi-unit">${esc(unit || "")}</span></div>
      ${note ? `<div class="kpi-note">${esc(note)}</div>` : ""}
    </div>`;

  const badge = (text, tone = "") => `<span class="badge ${tone}">${esc(text)}</span>`;

  const tripRow = (trip) => `
    <button class="row" data-kind="trip" data-id="${esc(trip.id)}">
      <div class="row-main">
        <div class="row-title">${esc(stamp(trip.started_at))}</div>
        <div class="row-sub">${esc(num(trip.distance_km, 1))} km · ${esc(duration(trip.moving_s))} moving${trip.max_speed_kmh ? ` · ${esc(num(trip.max_speed_kmh))} km/h max` : ""}</div>
      </div>
      <div class="row-side">
        <div class="row-value">${trip.consumption_kwh_100km !== null ? `${esc(num(trip.consumption_kwh_100km, 1))} <small>kWh/100km</small>` : "–"}</div>
        <div class="row-sub">${trip.soc_start !== null && trip.soc_end !== null ? `${esc(num(trip.soc_start))}% → ${esc(num(trip.soc_end))}%` : ""}</div>
      </div>
    </button>`;

  const chargeRow = (charge) => `
    <button class="row" data-kind="charge" data-id="${esc(charge.id)}">
      <div class="row-main">
        <div class="row-title">${esc(stamp(charge.started_at))} ${charge.is_dc ? badge("DC", "dc") : badge("AC", "ac")}${charge.estimated ? badge("est.", "muted") : ""}</div>
        <div class="row-sub">${esc(num(charge.energy_kwh, 1))} kWh · ${esc(duration(charge.duration_s))}${charge.peak_power_kw ? ` · ${esc(num(charge.peak_power_kw, 1))} kW peak` : ""}</div>
      </div>
      <div class="row-side">
        <div class="row-value">${charge.cost !== null ? esc(money(charge.cost, charge.currency)) : `${esc(num(charge.energy_kwh, 1))} <small>kWh</small>`}</div>
        <div class="row-sub">${charge.soc_start !== null && charge.soc_end !== null ? `${esc(num(charge.soc_start))}% → ${esc(num(charge.soc_end))}%` : ""}</div>
      </div>
    </button>`;

  /* ── the panel ──────────────────────────────────────────── */

  class XpengCardataPanel extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this._hass = null;
      this._meta = null;
      this._tab = "overview";
      this._days = 30;
      this._cache = {};
      this._detail = null;
      this._loading = false;
      this._error = null;
    }

    set hass(hass) {
      const first = !this._hass;
      this._hass = hass;
      if (first) this._boot();
    }

    connectedCallback() {
      if (this._hass) this._boot();
    }

    async _boot() {
      if (this._booted) return;
      this._booted = true;
      await this._loadMeta();
      await this._load();
    }

    async _api(path, params = {}) {
      const query = new URLSearchParams();
      Object.entries(params).forEach(([key, value]) => {
        if (value !== null && value !== undefined && value !== "") query.set(key, value);
      });
      const suffix = query.toString() ? `?${query}` : "";
      return this._hass.callApi("GET", `${ENDPOINT}${path}${suffix}`);
    }

    async _loadMeta() {
      try {
        this._meta = await this._api("/meta");
      } catch (err) {
        this._meta = { enabled: false, error: String(err) };
      }
    }

    async _load(force = false) {
      if (!this._meta || this._meta.enabled === false) {
        this._render();
        return;
      }
      const key = `${this._tab}:${this._days}`;
      if (!force && this._cache[key]) {
        this._render();
        return;
      }
      this._loading = true;
      this._error = null;
      this._render();
      try {
        this._cache[key] = await this._api(this._path(), this._query());
      } catch (err) {
        this._error = err?.message || String(err);
      } finally {
        this._loading = false;
        this._render();
      }
    }

    _path() {
      return {
        overview: "/overview", trips: "/trips", charging: "/charging",
        battery: "/battery", parked: "/parked", reports: "/report", import: "/import",
      }[this._tab] || "/overview";
    }

    _query() {
      const days = this._days === 0 ? 3650 : this._days;
      if (this._tab === "overview") return { days };
      if (this._tab === "trips") return { days: Math.max(days, 90) };
      if (this._tab === "charging") return { days: Math.max(days, 90) };
      if (this._tab === "battery") return { days: Math.max(days, 90) };
      if (this._tab === "parked") return { days: Math.max(days, 90) };
      if (this._tab === "import") return {};
      return { days: Math.max(days, 365) };
    }

    _data() {
      return this._cache[`${this._tab}:${this._days}`];
    }

    _selectTab(tab) {
      if (this._tab === tab) return;
      this._tab = tab;
      this._detail = null;
      this._load();
    }

    _setDays(days) {
      this._days = days;
      this._detail = null;
      this._load(true);
    }

    async _disableRecording() {
      if (!window.confirm("Stop recording new trips and samples? Existing data is kept.")) return;
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, { enabled: false });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(`Could not stop recording: ${err?.message || err}`);
      }
    }

    async _enableRecording() {
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, { enabled: true });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(`Could not enable recording: ${err?.message || err}`);
      }
    }

    async _promptRate() {
      const current = this._meta?.rate;
      const answer = window.prompt(
        "Energy rate per kWh (e.g. 0.32). Leave blank to hide cost figures.",
        current === null || current === undefined ? "" : String(current),
      );
      if (answer === null) return;
      const rate = answer.trim() === "" ? 0 : Number(answer);
      if (!Number.isFinite(rate) || rate < 0 || rate > 10) {
        window.alert("Enter a rate between 0 and 10 per kWh.");
        return;
      }
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, { rate });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(`Could not save the rate: ${err?.message || err}`);
      }
    }

    async _saveChargeCost(clear = false) {
      const detail = this._detail;
      if (!detail || detail.kind !== "charge") return;
      let cost = null;
      if (!clear) {
        const raw = this.shadowRoot.querySelector("[data-charge-cost]")?.value ?? "";
        if (raw.trim() !== "") {
          cost = Number(raw);
          if (!Number.isFinite(cost) || cost < 0 || cost > 100000) {
            window.alert("Enter the total paid (0 for free), or leave it empty to use the rate.");
            return;
          }
        }
      }
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/charge_cost`, { id: detail.id, cost });
        this._cache = {};
        await this._openDetail("charge", detail.id);
      } catch (err) {
        window.alert(`Could not save the cost: ${err?.message || err}`);
      }
    }

    async _openDetail(kind, id) {
      const key = `${kind}:${id}`;
      this._detail = { kind, id, data: this._cache[key] || null, loading: true };
      this._render();
      try {
        const data = await this._api(kind === "trip" ? "/trips" : "/charging", { id });
        this._detail.data = data;
        this._cache[key] = data;
      } catch (err) {
        this._detail.error = err?.message || String(err);
      } finally {
        this._detail.loading = false;
        this._render();
      }
    }

    /* ── render ── */

    _render() {
      if (this._map) {
        try { this._map.remove(); } catch (err) { /* already detached */ }
        this._map = null;
      }
      const meta = this._meta || {};
      const body = !meta.enabled ? this._disabled()
        : this._detail ? this._detailView()
          : this._tabView();
      this.shadowRoot.innerHTML = `
        <style>${STYLE}</style>
        <div class="wrap">
          ${this._header()}
          ${meta.enabled === false ? "" : this._tabs()}
          ${this._error ? `<div class="error">${esc(this._error)}</div>` : ""}
          ${this._loading ? `<div class="loading"><span class="spinner"></span>Reading the local store…</div>` : body}
          <footer>Local data · recorded by xpengtk${meta.version ? ` v${esc(meta.version)}` : ""}${meta.recorder?.samples !== undefined ? ` · ${num(meta.recorder.samples)} samples` : ""}</footer>
        </div>`;
      this._bind();
      this._renderMap();
    }

    _header() {
      const meta = this._meta || {};
      const vehicle = meta.vehicle || {};
      const live = this._data()?.live || meta.recorder?.live || {};
      const title = vehicle.name || "XPENG Data";
      const tail = vehicle.vin ? `…${String(vehicle.vin).slice(-6)}` : "";
      const state = live.available
        ? `${num(live.soc)}% · ${num(live.range_km)} km${live.charging ? " · charging" : ""}`
        : "no live reading yet";
      return `
        <header>
          <div>
            <h1>${esc(title)}</h1>
            <p class="muted">${esc(tail)} · ${esc(state)}</p>
          </div>
          <div class="header-actions">
            ${[7, 30, 90, 0].map((days) => `<button class="chip ${days === this._days ? "on" : ""}" data-days="${days}">${days === 0 ? "All" : `${days}d`}</button>`).join("")}
            <button class="icon" data-refresh title="Refresh">↻</button>
          </div>
        </header>`;
    }

    _tabs() {
      return `<nav class="tabs">${TABS.map(([id, label]) =>
        `<button class="tab ${id === this._tab && !this._detail ? "on" : ""}" data-tab="${id}">${esc(label)}</button>`
      ).join("")}</nav>`;
    }

    _disabled() {
      return `<div class="card empty-state">
        <h2>Local recording is off</h2>
        <p>The car entities still work. Turning recording on builds trips, charges and
        reports from the telemetry Home Assistant already receives. Data stays in this
        Home Assistant instance.</p>
        <button class="chip on" data-enable>Turn on local recording</button>
        ${this._meta?.error ? `<p class="muted">${esc(this._meta.error)}</p>` : ""}
      </div>`;
    }

    _tabView() {
      const data = this._data();
      if (!data) return `<div class="card skeleton">Loading…</div>`;
      if (this._tab === "overview") return this._overview(data);
      if (this._tab === "trips") return this._trips(data);
      if (this._tab === "charging") return this._charging(data);
      if (this._tab === "battery") return this._battery(data);
      if (this._tab === "parked") return this._parked(data);
      if (this._tab === "import") return this._import(data);
      return this._reports(data);
    }

    _overview(data) {
      const kpis = data.kpis || {};
      const live = data.live || {};
      const series = data.series || [];
      return `
        <section class="kpis">
          ${kpi("Distance", num(kpis.distance_km, 0), "km", `${num(kpis.trips)} trips`)}
          ${kpi("Energy charged", num(kpis.charge_kwh, 0), "kWh", `${num(kpis.charges)} charges`)}
          ${kpi("Efficiency", kpis.consumption_kwh_100km === null ? "–" : num(kpis.consumption_kwh_100km, 1), "kWh/100km", "from trips with energy")}
          <div class="kpi">
            <div class="kpi-label">Cost</div>
            <div class="kpi-value">${kpis.cost === null ? "–" : num(kpis.cost, 2)}<span class="kpi-unit">${esc(kpis.currency || "")}</span></div>
            <div class="kpi-note">${kpis.cost === null
              ? `<button class="link" data-set-rate>Set an energy rate</button>`
              : "saved charge totals or the rate"}</div>
          </div>
        </section>

        ${live.available ? `<section class="live card">
          <div class="live-item"><span class="live-label">Battery</span><strong>${num(live.soc)}%</strong></div>
          <div class="live-item"><span class="live-label">Range</span><strong>${num(live.range_km)} km</strong></div>
          <div class="live-item"><span class="live-label">Odometer</span><strong>${num(live.odometer_km)} km</strong></div>
          <div class="live-item"><span class="live-label">${live.charging ? "Charging at" : "Last update"}</span><strong>${live.charging ? `${num(live.power_kw, 1)} kW` : esc(ago(live.ts))}</strong></div>
        </section>` : ""}

        <section class="card">
          <div class="card-head"><h2>Distance</h2><span class="muted">${(data.period?.days || 0) >= 3650 ? "all recorded time" : `last ${num(data.period?.days || 0)} days`}</span></div>
          ${areaChart(series, { key: "distance_km", label: "km" })}
        </section>
        <section class="card">
          <div class="card-head"><h2>Energy charged</h2><span class="muted">kWh per day</span></div>
          ${barChart(series, { key: "charge_kwh", label: "kWh" })}
        </section>

        <div class="grid-2">
          <section class="card">
            <div class="card-head"><h2>Recent trips</h2><button class="link" data-tab="trips">All trips →</button></div>
            ${(data.recent_trips || []).length ? data.recent_trips.map(tripRow).join("") : `<div class="empty">No trips recorded yet.</div>`}
          </section>
          <section class="card">
            <div class="card-head"><h2>Recent charges</h2><button class="link" data-tab="charging">All charges →</button></div>
            ${(data.recent_charges || []).length ? data.recent_charges.map(chargeRow).join("") : `<div class="empty">No charges recorded yet.</div>`}
          </section>
        </div>

        <section class="card highlights">
          <div class="card-head"><h2>Highlights</h2></div>
          <div class="highlight-grid">
            ${this._highlight("Longest trip", data.highlights?.longest_trip, (item) => `${num(item.distance_km, 1)} km`)}
            ${this._highlight("Biggest charge", data.highlights?.biggest_charge, (item) => `${num(item.energy_kwh, 1)} kWh`)}
            ${this._highlight("Fastest charge", data.highlights?.fastest_charge, (item) => `${num(item.peak_power_kw, 1)} kW`)}
          </div>
        </section>`;
    }

    _highlight(label, item, value) {
      if (!item) return `<div class="highlight"><span>${esc(label)}</span><strong>–</strong></div>`;
      return `<div class="highlight"><span>${esc(label)}</span><strong>${esc(value(item))}</strong><small>${esc(stamp(item.started_at))}</small></div>`;
    }

    _trips(data) {
      const trips = data.trips || [];
      const totals = data.totals || {};
      return `
        <section class="kpis small">
          ${kpi("Trips", num(totals.trips), "", data.period?.from + " – " + data.period?.to)}
          ${kpi("Distance", num(totals.distance_km, 0), "km")}
          ${kpi("Energy", num(totals.energy_kwh, 1), "kWh")}
          ${kpi("Efficiency", totals.consumption_kwh_100km === null ? "–" : num(totals.consumption_kwh_100km, 1), "kWh/100km")}
        </section>
        <section class="card">
          <div class="card-head"><h2>Trip log</h2><span class="muted">${trips.length} recorded</span></div>
          ${trips.length ? trips.map(tripRow).join("") : `<div class="empty">No trips yet. Recording starts from now; a drive appears here after it ends.</div>`}
        </section>`;
    }

    _charging(data) {
      const charges = data.charges || [];
      const totals = data.totals || {};
      return `
        <section class="kpis small">
          ${kpi("Charges", num(totals.charges), "", `${num(totals.ac)} AC · ${num(totals.dc)} DC`)}
          ${kpi("Energy", num(totals.energy_kwh, 0), "kWh")}
          ${kpi("Cost", totals.cost === null ? "–" : num(totals.cost, 2), data.currency || "", data.rate ? `saved totals or ${num(data.rate, 3)}/kWh` : "saved totals, or set a rate")}
        </section>
        <section class="card">
          <div class="card-head"><h2>Charging sessions</h2><span class="muted">${charges.length} recorded</span></div>
          ${charges.length ? charges.map(chargeRow).join("") : `<div class="empty">No charges yet. A session is recorded when the car reports charging power or state.</div>`}
        </section>`;
    }

    _battery(data) {
      const live = data.live || {};
      const soc = data.soc || {};
      const histogram = soc.start_histogram || [];
      const maxBucket = Math.max(...histogram, 1);
      return `
        <div class="grid-2">
          <section class="card">
            <div class="card-head"><h2>Right now</h2></div>
            <div class="battery-now">
              <div class="ring" style="--pct:${Math.max(0, Math.min(100, Number(live.soc) || 0))}">
                <span>${num(live.soc)}%</span>
              </div>
              <div class="battery-stats">
                <div><span>Range</span><strong>${num(live.range_km)} km</strong></div>
                <div><span>Odometer</span><strong>${num(live.odometer_km)} km</strong></div>
                <div><span>${live.charging ? "Charging" : "Plugged in"}</span><strong>${live.charging ? `${num(live.power_kw, 1)} kW` : live.plugged ? "yes" : "no"}</strong></div>
                <div><span>Updated</span><strong>${esc(ago(live.ts))}</strong></div>
              </div>
            </div>
          </section>
          <section class="card">
            <div class="card-head"><h2>Tyres</h2><span class="muted">${data.archive_tyres ? "from the last export" : "kPa"}</span></div>
            <div class="tyres">
              ${["Front left", "Front right", "Rear left", "Rear right"].map((label, index) => {
                const values = (live.tyres_kpa || []).some((value) => value !== null)
                  ? live.tyres_kpa
                  : (data.archive_tyres?.tyres_kpa || []);
                return `<div class="tyre"><span>${esc(label)}</span><strong>${num(values[index])}</strong></div>`;
              }).join("")}
            </div>
            <p class="muted small-note">${esc(data.note || "")}</p>
          </section>
        </div>

        <div class="grid-2">
          <section class="card">
            <div class="card-head"><h2>Charging habits</h2><span class="muted">SoC at plug-in</span></div>
            <div class="histogram">
              ${histogram.map((count, index) => `
                <div class="hist-col">
                  <div class="hist-bar" style="height:${Math.max(3, Math.round(count / maxBucket * 100))}%"></div>
                  <span>${index * 10}%</span>
                </div>`).join("")}
            </div>
            <div class="pairs">
              <div><span>Average start</span><strong>${soc.charge_start_avg === null ? "–" : num(soc.charge_start_avg) + "%"}</strong></div>
              <div><span>Average finish</span><strong>${soc.charge_end_avg === null ? "–" : num(soc.charge_end_avg) + "%"}</strong></div>
              <div><span>Sessions</span><strong>${num(data.charges?.total)}</strong></div>
            </div>
          </section>
          <section class="card">
            <div class="card-head"><h2>Charge mix</h2></div>
            <div class="pairs">
              <div><span>AC sessions</span><strong>${num(data.charges?.ac)}</strong></div>
              <div><span>DC sessions</span><strong>${num(data.charges?.dc)}</strong></div>
              <div><span>Usable pack</span><strong>${data.usable_kwh ? `${num(data.usable_kwh, 1)} kWh` : "not set"}</strong></div>
              <div><span>Measured capacity</span><strong>${data.capacity_estimate ? `${num(data.capacity_estimate, 1)} kWh` : "–"}</strong></div>
              <div><span>Pack voltage</span><strong>${data.pack_voltage ? `${num(data.pack_voltage.min)}–${num(data.pack_voltage.max)} V` : "–"}</strong></div>
            </div>
          </section>
        </div>`;
    }

    _parked(data) {
      const totals = data.totals || {};
      const live = data.live || {};
      const series = data.daily || [];
      const conditions = data.conditions || [];
      const combinations = data.combinations || [];
      const episodes = data.episodes || [];
      const signals = data.signals || {};
      const wakeTracking = data.wake_tracking || {};
      const useKwh = Boolean(data.vehicle && data.vehicle.usable_kwh);
      const wakesKnown = Boolean(wakeTracking.recorded);
      const flag = (value) => value === null || value === undefined
        ? `<strong class="flag-unknown">not reported</strong>`
        : `<strong class="${Number(value) > 0 ? "flag-on" : "flag-off"}">${Number(value) > 0 ? "on" : "off"}</strong>`;
      const verdictBadge = (verdict) => {
        if (verdict === "higher") return badge("higher", "dc");
        if (verdict === "lower") return badge("lower", "ac");
        if (verdict === "similar") return badge("no clear difference", "muted");
        return badge("not enough data", "muted");
      };
      return `
        <section class="kpis">
          ${kpi("Drain while parked", num(totals.drain_pct, 1), "%", `${num(totals.drain_kwh, 1)} kWh estimated`)}
          ${kpi("Rate", num(totals.rate_pct_per_day, 2), "%/day", totals.rate_kwh_per_day === null ? "" : `${num(totals.rate_kwh_per_day, 2)} kWh/day`)}
          ${kpi("Parked time", duration((totals.hours || 0) * 3600), "", `${num(totals.episodes)} sessions`)}
          ${kpi("Cost", missing(totals.cost) ? "–" : num(totals.cost, 2), data.currency || "", missing(totals.cost) ? "set an energy rate to price it" : "at the configured rate")}
          ${kpi("Wakes", wakesKnown ? num(totals.wakes) : "–", "", wakesKnown ? `${num(totals.wakes_per_day, 1)}/day · ${num(totals.wakes_integration)} by this integration` : "not recorded yet")}
        </section>

        ${live.available ? `<section class="card">
          <div class="card-head"><h2>${live.parked ? "Parked now" : "Last reading"}</h2>
            <span class="muted">${live.parked && live.parked_since ? `since ${esc(stamp(live.parked_since))} · ${esc(duration(live.parked_seconds))}` : esc(ago(live.ts))}</span></div>
          <div class="pairs wide">
            <div><span>Battery</span><strong>${num(live.soc)}%</strong></div>
            <div><span>Range</span><strong>${num(live.range_km)} km</strong></div>
            <div><span>Drained this park</span><strong>${missing(live.parked_drain_pct) ? "–" : `${num(live.parked_drain_pct, 1)}%`}</strong></div>
            <div><span>Wakes this park</span><strong>${missing(live.wakes) ? "–" : num(live.wakes)}</strong></div>
            <div><span>X-Guard</span>${flag(live.xguard)}</div>
            <div><span>12 V socket</span>${flag(live.trunk_power)}</div>
            <div><span>A/C or heating</span>${flag(live.hvac)}</div>
            <div><span>Cabin</span><strong>${missing(live.cabin_c) ? "–" : `${num(live.cabin_c, 1)} °C`}</strong></div>
            <div><span>Battery preheating</span>${flag(live.keep_warm)}</div>
          </div>
        </section>` : ""}

        <section class="card">
          <div class="card-head"><h2>Drain per day</h2><span class="muted">${useKwh ? "kWh lost while parked" : "% lost while parked"}</span></div>
          ${barChart(series, useKwh ? { key: "drain_kwh", label: "kWh" } : { key: "drain_pct", label: "%" })}
        </section>

        <section class="card">
          <div class="card-head"><h2>Likely causes</h2><span class="muted">${conditions.length && conditions.some((c) => c.verdict !== "insufficient") ? "what separates the sessions" : "no comparison possible yet"}</span></div>
          ${(data.findings || []).length
            ? `<ul class="findings">${data.findings.map((line) => `<li>${esc(line)}</li>`).join("")}</ul>`
            : `<div class="empty">No park sessions long enough to compare yet.</div>`}
          ${conditions.length ? `<table class="months">
            <thead><tr><th>Condition</th><th>On %/day</th><th>Off %/day</th><th>Difference</th><th>Sessions</th></tr></thead>
            <tbody>${conditions.map((row) => `<tr>
              <td>${esc(row.label)} ${verdictBadge(row.verdict)}</td>
              <td>${missing(row.on.rate_pct_per_day) ? "–" : num(row.on.rate_pct_per_day, 2)}</td>
              <td>${missing(row.off.rate_pct_per_day) ? "–" : num(row.off.rate_pct_per_day, 2)}</td>
              <td>${missing(row.delta_pct_per_day) ? "–" : `${row.delta_pct_per_day > 0 ? "+" : ""}${num(row.delta_pct_per_day, 2)}`}</td>
              <td>${num(row.on.episodes)} on · ${num(row.off.episodes)} off</td>
            </tr>`).join("")}</tbody>
          </table>` : ""}
          <p class="muted small-note">${esc(data.note || "")}</p>
        </section>

        ${combinations.length ? `<section class="card">
          <div class="card-head"><h2>X-Guard and the 12 V socket</h2><span class="muted">sessions of 4 h or more</span></div>
          <table class="months">
            <thead><tr><th>Both were…</th><th>Sessions</th><th>Hours</th><th>Drain</th><th>Rate</th></tr></thead>
            <tbody>${combinations.map((row) => `<tr>
              <td>${esc(row.label)}</td>
              <td>${num(row.episodes)}</td>
              <td>${num(row.hours, 1)}</td>
              <td>${num(row.drain_kwh, 2)} kWh</td>
              <td>${missing(row.rate_pct_per_day) ? "–" : `${num(row.rate_pct_per_day, 2)} %/day`}</td>
            </tr>`).join("")}</tbody>
          </table>
        </section>` : ""}

        <section class="card">
          <div class="card-head"><h2>Park sessions</h2><span class="muted">${episodes.length} recorded${totals.excluded ? ` · ${num(totals.excluded)} excluded as likely drives` : ""}</span></div>
          ${episodes.length
            ? [...episodes].reverse().map((episode) => this._parkedRow(episode, wakeTracking.since)).join("")
            : `<div class="empty">No park session yet. A car left standing for half an hour appears here.</div>`}
          <p class="muted small-note">Drain is the charge the car reported at the end minus the start of a park; XPENG reports whole percent, so it is an estimate. A session whose rate is too fast to be standby drain is shown but left out of the totals.</p>
        </section>

        <section class="card">
          <div class="card-head"><h2>Cause signals</h2></div>
          ${signals.recorded
            ? `<p class="muted">X-Guard, the 12 V socket, climate and battery preheating are recorded from <strong>${esc(stamp(signals.since))}</strong>. Sessions before that show drain only.</p>`
            : `<p class="muted">No cause signal has been recorded yet — only drain. This build stores X-Guard, the 12 V socket, climate and battery preheating from the next sample onward.</p>`}
          <p class="muted small-note">${esc(data.wake_note || "")} A wake is a full state after at least ten minutes without one, so the same event is counted once however long the car stays awake. A wake caused by a force-upload from this integration is counted as such; a wake caused by a key or phone left close enough to keep the car awake looks the same as one caused by the app.</p>
        </section>`;
    }

    _parkedRow(episode, wakesSince) {
      const untracked = Boolean(wakesSince) && Number(episode.started_at || 0) < Number(wakesSince);
      const flags = episode.flags || {};
      const on = (key) => Number((flags[key] || {}).on_share) >= 0.5;
      const tags = [];
      if (on("xguard")) tags.push(badge("X-Guard", "warn"));
      if (on("trunk_power")) tags.push(badge("12 V", "warn"));
      if (on("hvac")) {
        tags.push(badge(
          episode.hvac_kind === "cool" ? "A/C" : episode.hvac_kind === "heat" ? "Heating" : "Climate",
          "warn",
        ));
      }
      if (on("keep_warm")) tags.push(badge("preheat", "warn"));
      if (episode.ongoing) tags.push(badge("now", "ac"));
      if (episode.grade === "short") tags.push(badge("short", "muted"));
      if (!episode.plausible) tags.push(badge("likely a drive", "muted"));
      return `
        <div class="row parked-row">
          <div class="row-main">
            <div class="row-title">${esc(stamp(episode.started_at))} · ${esc(duration(episode.seconds))} ${tags.join("")}</div>
            <div class="row-sub">${missing(episode.soc_start) ? "" : `${esc(num(episode.soc_start))}% → ${esc(num(episode.soc_end))}%`}${missing(episode.drain_kwh) ? "" : ` · ${esc(num(episode.drain_kwh, 2))} kWh`}${episode.wakes ? ` · ${esc(num(episode.wakes))} wake${episode.wakes === 1 ? "" : "s"}` : untracked ? " · wakes not recorded" : ""}${missing(episode.cabin_max_c) ? "" : ` · cabin max ${esc(num(episode.cabin_max_c, 1))} °C`}</div>
          </div>
          <div class="row-side">
            <div class="row-value">${num(episode.rate_pct_per_day, 2)} <small>%/day</small></div>
            <div class="row-sub">${missing(episode.rate_kwh_per_day) ? "" : `${esc(num(episode.rate_kwh_per_day, 2))} kWh/day`}</div>
          </div>
        </div>`;
    }

    _import(data) {
      if (!data || data.enabled === false) {
        return `<div class="card empty-state"><h2>Backfill is unavailable</h2>
          <p>Turn local recording on first; the importer shares its database.</p></div>`;
      }
      const history = data.history || [];
      const busy = data.status === "parsing";
      return `
        <section class="card recording-row">
          <div>
            <h2>Local recording is on</h2>
            <p class="muted small-note">Every trip, charge and sample below is being written to
            <code>/config/xpeng-cardata/</code>. Turning it off keeps everything already
            recorded and leaves the car entities alone.</p>
          </div>
          <button class="chip" data-disable>Turn off recording</button>
        </section>

        <section class="card import-note">
          <h2>Get the export from XPENG</h2>
          <p>Request it at <code>xpeng.com/data-act</code> signed in as the
          <strong>vehicle owner's account</strong> — not the shared account this
          integration uses. XPENG emails a download link; save the ZIP and put it
          below. No XPENG login is needed here.</p>
        </section>

        <div class="grid-2">
          <section class="card">
            <div class="card-head"><h2>Upload a ZIP</h2><span class="muted">max 250 MB</span></div>
            <input type="file" accept=".zip,application/zip" class="file">
            <button class="chip on upload" data-upload>Upload and import</button>
            <p class="muted small-note">The file is kept in the watched folder under
            <code>imported/</code> after parsing.</p>
          </section>

          <section class="card">
            <div class="card-head"><h2>Watched folder</h2><span class="muted">${busy ? `importing ${esc(data.current || "…")}…` : `${num(data.pending)} waiting`}</span></div>
            <code class="path">${esc(data.directory || "")}</code>
            <button class="chip" data-scan>Scan now</button>
            <button class="link" data-edit-folder>Change folder</button>
            <p class="muted small-note">Sync your Google Drive archive into this folder
            (for example <code>rclone copy "gdrive:XPENG Data" ${esc(data.directory || "/share/xpeng-data")} --include "*.zip"</code>)
            and the next scan imports it.</p>
          </section>
        </div>

        <section class="card">
          <div class="card-head"><h2>Imported</h2><span class="muted">${num(data.imports ?? history.length)} files · ${num(data.imported_trips)} trips · ${num(data.imported_charges)} charges · ${num(data.archive_samples)} archive rows</span></div>
          ${data.last_error ? `<div class="error">${esc(data.last_error)}</div>` : ""}
          ${history.length ? `<table class="months imports">
            <thead><tr><th>File</th><th>When</th><th>Trips</th><th>Charges</th><th>Archive</th><th>Skipped</th><th>Seconds</th></tr></thead>
            <tbody>${history.map((row) => `<tr>
              <td class="file-cell">${esc(row.filename)}${row.error ? ` <span class="badge dc">failed</span>` : ""}</td>
              <td>${esc(stamp(row.imported_at))}</td>
              <td>${num(row.trips)}</td>
              <td>${num(row.charges)}</td>
              <td>${num(row.archive)}</td>
              <td>${num(row.skipped)}</td>
              <td>${num(row.seconds, 1)}</td>
            </tr>`).join("")}</tbody>
          </table>${(data.imports || 0) > history.length
            ? `<p class="muted small-note">Showing the latest ${num(history.length)} of ${num(data.imports)} import runs; the others are already in the charts.</p>`
            : ""}` : `<div class="empty">No ZIP imported yet. Backfilled rows appear in Trips and Charging alongside live ones.</div>`}
        </section>

        <section class="card">
          <div class="card-head"><h2>EVConduit auto-pull</h2><span class="muted">${data.evconduit?.last ? `checked ${esc(ago(data.evconduit.last.at))}` : "not checked yet"}</span></div>
          <label class="check"><input type="checkbox" data-evc-enabled ${data.evconduit?.enabled ? "checked" : ""}> Pull new export files automatically (every 6 h)</label>
          <input class="gps-device" data-evc-url value="${esc(data.evconduit?.url || "https://backend.evconduit.com")}" placeholder="https://backend.evconduit.com">
          <input class="gps-device" type="password" data-evc-key placeholder="${data.evconduit?.configured ? "API key saved — leave blank to keep it" : "EVConduit API key (evc_…)"}">
          <button class="chip" data-evc-save>Save</button>
          <button class="chip on" data-evc-pull>Pull now</button>
          ${data.evconduit?.configured ? `<button class="link" data-evc-clear>Remove key</button>` : ""}
          <p class="muted small-note">The key is from your EVConduit profile (the same key the EVConduit
          integration uses). Only the read-only <code>/v1/xpeng/export-files</code> list is called; each
          ZIP is fetched through its short-lived signed URL. Files whose window is already recorded are skipped.</p>
          ${data.evconduit?.last?.error ? `<div class="error">${esc(data.evconduit.last.error)}</div>` : ""}
        </section>

        <section class="card">
          <div class="card-head"><h2>GPSLogger tracks</h2><span class="muted">${num(data.gps?.tracks)} mapped</span></div>
          ${data.gps?.available
            ? `<p class="muted small-note">Positions for backfilled trips come from
               <code>${esc(data.gps.path)}</code>. Pick the car's tracker:</p>
               <select class="gps-device" data-gps-device>
                 ${(data.gps.devices || []).map((entry) => `<option value="${esc(entry.device)}" ${entry.device === data.gps.device ? "selected" : ""}>${esc(entry.name || entry.device)} · ${num(entry.n)} fixes</option>`).join("")}
               </select>
               <button class="chip" data-attach-gps>Attach GPS tracks</button>`
            : `<p class="muted small-note">No GPSLogger database found at
               <code>${esc(data.gps?.path || "/config/gps/gpslogger.db")}</code>.
               Backfilled trips stay without a map.</p>`}
          <p class="muted small-note">Only export trips without a track are touched, and only
          inside the tracker's coverage. Live trips keep the car's own GPS.</p>
        </section>

        <section class="card">
          <h2>What backfill does not do</h2>
          <p class="muted small-note">Only the period before local recording began is imported:
          rows that overlap live data are skipped, so a drive the car reported keeps its GPS
          track. The export has no coordinates of its own, so a backfilled trip has no map.
          Re-importing an overlapping window is idempotent.</p>
        </section>`;
    }

    async _saveEvconduit() {
      const enabled = this.shadowRoot.querySelector("[data-evc-enabled]")?.checked === true;
      const url = this.shadowRoot.querySelector("[data-evc-url]")?.value?.trim();
      const key = this.shadowRoot.querySelector("[data-evc-key]")?.value?.trim();
      const body = { evconduit_enabled: enabled, evconduit_url: url };
      if (key) body.evconduit_key = key;
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, body);
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(`Could not save EVConduit settings: ${err?.message || err}`);
      }
    }

    async _clearEvconduit() {
      if (!window.confirm("Remove the stored EVConduit API key and stop auto-pull?")) return;
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, {
          evconduit_clear_key: true, evconduit_enabled: false,
        });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(`Could not clear the key: ${err?.message || err}`);
      }
    }

    async _pullEvconduit() {
      try {
        const result = await this._hass.callApi("POST", `${ENDPOINT}/import/evconduit`, {});
        this._cache[`import:${this._days}`] = null;
        await this._load(true);
        window.alert(
          result.enabled === false
            ? "Enable auto-pull and save a key first."
            : `${num(result.downloaded)} downloaded, ${num(result.skipped)} skipped, ${num(result.checked)} listed.` +
              (result.error ? `\nError: ${result.error}` : ""),
        );
      } catch (err) {
        window.alert(`EVConduit pull failed: ${err?.message || err}`);
      }
    }

    async _attachGps() {
      try {
        const result = await this._hass.callApi("POST", `${ENDPOINT}/import/gps`, {});
        this._cache[`import:${this._days}`] = null;
        await this._load(true);
        window.alert(
          `${num(result.attached)} trip(s) mapped` +
          (result.without ? `, ${num(result.without)} without usable fixes` : "") + ".",
        );
      } catch (err) {
        window.alert(`Could not attach GPS: ${err?.message || err}`);
      }
    }

    async _setGpsDevice(device) {
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, { gps_device: device });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(`Could not change the tracker: ${err?.message || err}`);
      }
    }

    async _promptFolder() {
      const current = this._data()?.directory || "/share/xpeng-data";
      const answer = window.prompt("Folder to watch for export ZIPs", current);
      if (answer === null) return;
      const folder = answer.trim();
      if (!folder.startsWith("/")) { window.alert("Enter an absolute path."); return; }
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/settings`, { import_dir: folder });
        this._cache = {};
        await this._loadMeta();
        await this._load(true);
      } catch (err) {
        window.alert(`Could not change the folder: ${err?.message || err}`);
      }
    }

    async _uploadZip() {
      const input = this.shadowRoot.querySelector("input.file");
      const file = input?.files?.[0];
      if (!file) { window.alert("Choose a ZIP first."); return; }
      const form = new FormData();
      form.append("file", file);
      try {
        const path = `/api/${ENDPOINT}/import`;
        let response;
        if (typeof this._hass.fetchWithAuth === "function") {
          response = await this._hass.fetchWithAuth(path, { method: "POST", body: form });
        } else {
          const token = this._hass.auth?.data?.access_token;
          response = await fetch(path, {
            method: "POST",
            headers: token ? { Authorization: `Bearer ${token}` } : {},
            body: form,
          });
        }
        if (!response.ok) {
          const detail = await response.json().catch(() => ({}));
          throw new Error(detail.message || detail.error || `HTTP ${response.status}`);
        }
        this._cache[`import:${this._days}`] = null;
        await this._pollImport();
      } catch (err) {
        window.alert(`Upload failed: ${err?.message || err}`);
      }
    }

    async _scanNow() {
      try {
        await this._hass.callApi("POST", `${ENDPOINT}/import/scan`, {});
        await this._pollImport();
      } catch (err) {
        window.alert(`Scan failed: ${err?.message || err}`);
      }
    }

    async _pollImport() {
      this._tab = "import";
      this._cache[`import:${this._days}`] = null;
      // A 23 MB export took about three minutes to parse on a real install.
      // The old 20 x 3 s window gave up after a minute and left the page
      // saying "parsing…" with no sign that the import had finished.
      const deadline = Date.now() + 10 * 60 * 1000;
      while (Date.now() < deadline) {
        await this._load(true);
        const data = this._cache[`import:${this._days}`];
        if (data && data.status !== "parsing" && !data.pending) return;
        await new Promise((resolve) => setTimeout(resolve, 3000));
      }
    }

    _reports(data) {
      const months = data.months || [];
      const lifetime = data.lifetime || {};
      return `
        <section class="kpis small">
          ${kpi("Lifetime distance", num(lifetime.distance_km, 0), "km")}
          ${kpi("Lifetime charges", num(lifetime.charges), "", lifetime.charge_kwh ? `${num(lifetime.charge_kwh, 0)} kWh` : "")}
          ${kpi("Lifetime trips", num(lifetime.trips), "")}
          ${kpi("Best efficiency", data.consumption_kwh_100km === null ? "–" : num(data.consumption_kwh_100km, 1), "kWh/100km")}
        </section>
        <section class="card">
          <div class="card-head"><h2>Monthly</h2><span class="muted">last 12 months</span></div>
          ${months.length ? `<table class="months">
            <thead><tr><th>Month</th><th>Distance</th><th>Energy</th><th>Charged</th><th>Trips</th><th>Charges</th><th>Cost</th></tr></thead>
            <tbody>${months.map((month) => `<tr>
              <td>${esc(new Date(`${month.month}-01T00:00:00`).toLocaleDateString(undefined, { month: "short", year: "numeric" }))}</td>
              <td>${num(month.distance_km, 0)} km</td>
              <td>${num(month.energy_kwh, 1)} kWh</td>
              <td>${num(month.charge_kwh, 1)} kWh</td>
              <td>${num(month.trips)}</td>
              <td>${num(month.charges)}</td>
              <td>${month.cost === null ? "–" : esc(money(month.cost, data.currency))}</td>
            </tr>`).join("")}</tbody>
          </table>` : `<div class="empty">A month appears once it has a trip or a charge.</div>`}
        </section>`;
    }

    async _ensureLeaflet() {
      if (!window.L) {
        if (!this.constructor._leafletLoad) {
          this.constructor._leafletLoad = new Promise((resolve, reject) => {
            const script = document.createElement("script");
            script.src = "/xpeng/vendor/leaflet/leaflet.js";
            script.async = true;
            script.onload = () => resolve();
            script.onerror = () => reject(new Error("Leaflet failed to load"));
            document.head.appendChild(script);
          });
        }
        await this.constructor._leafletLoad;
      }
      if (!this.constructor._leafletCss) {
        const response = await fetch("/xpeng/vendor/leaflet/leaflet.css");
        if (!response.ok) throw new Error("Leaflet CSS failed to load");
        this.constructor._leafletCss = await response.text();
      }
      if (!this.shadowRoot.querySelector("style[data-leaflet]")) {
        const style = document.createElement("style");
        style.dataset.leaflet = "1";
        style.textContent = this.constructor._leafletCss;
        this.shadowRoot.appendChild(style);
      }
    }

    _showMapFallback() {
      const map = this.shadowRoot.querySelector("[data-map]");
      const fallback = this.shadowRoot.querySelector("[data-map-fallback]");
      if (map) map.hidden = true;
      if (fallback) fallback.hidden = false;
    }

    _renderMap() {
      const container = this.shadowRoot.querySelector("[data-map]");
      const trip = this._detail && this._detail.data;
      const track = (trip && trip.track) || [];
      if (!container || track.length < 2) return;
      this._ensureLeaflet()
        .then(() => {
          if (!this.shadowRoot.contains(container)) return;
          const points = track
            .map((point) => [Number(point.lat), Number(point.lon)])
            .filter((point) => Number.isFinite(point[0]) && Number.isFinite(point[1]));
          if (points.length < 2) throw new Error("no usable coordinates");
          const map = window.L.map(container, {
            zoomControl: true,
            attributionControl: true,
          });
          window.L.tileLayer(TILE_URL, {
            maxZoom: 19,
            attribution: TILE_ATTRIBUTION,
          }).addTo(map);
          window.L.polyline(points, {
            color: "#4f46e5", weight: 4, opacity: 0.9, lineJoin: "round",
          }).addTo(map);
          const end = points.length - 1;
          window.L.circleMarker(points[0], {
            radius: 7, color: "#16a34a", fillColor: "#16a34a", fillOpacity: 1, weight: 2,
          }).addTo(map);
          window.L.circleMarker(points[end], {
            radius: 7, color: "#dc2626", fillColor: "#dc2626", fillOpacity: 1, weight: 2,
          }).addTo(map);
          map.fitBounds(points, { padding: [26, 26] });
          setTimeout(() => map.invalidateSize(), 150);
          this._map = map;
        })
        .catch(() => this._showMapFallback());
    }

    _detailView() {
      const detail = this._detail;
      if (!detail) return "";
      if (detail.loading) return `<div class="card skeleton">Loading…</div>`;
      if (detail.error) return `<div class="card empty-state"><h2>Could not load</h2><p>${esc(detail.error)}</p></div>`;
      const item = detail.data || {};
      return `
        <div class="detail-head">
          <button class="link" data-back>← Back</button>
          <h2>${esc(detail.kind === "trip" ? "Trip" : "Charge")} · ${esc(stamp(item.started_at))}</h2>
        </div>
        ${detail.kind === "trip" ? this._tripDetail(item) : this._chargeDetail(item)}`;
    }

    _tripDetail(trip) {
      return `
        <section class="kpis small">
          ${kpi("Distance", num(trip.distance_km, 1), "km")}
          ${kpi("Moving time", duration(trip.moving_s), "", duration(trip.duration_s) + " elapsed")}
          ${kpi("Efficiency", trip.consumption_kwh_100km === null ? "–" : num(trip.consumption_kwh_100km, 1), "kWh/100km")}
          ${kpi("Battery", trip.soc_start === null ? "–" : `${num(trip.soc_start)}% → ${num(trip.soc_end)}%`, "")}
        </section>
        <section class="card">
          <div class="card-head"><h2>Route</h2><span class="muted">${trip.track_source === "gpslogger" ? "from GPSLogger" : trip.track_complete ? "from recorded positions" : "no positions recorded"}</span></div>
          ${(trip.track || []).length >= 2
            ? `<div class="map" data-map></div>
               <div class="map-fallback" data-map-fallback hidden>${trackMap(trip.track)}</div>
               <div class="map-legend"><span><i class="dot start"></i>Start</span><span><i class="dot end"></i>End</span><span class="muted">${(trip.track || []).length} positions · OpenStreetMap</span></div>`
            : trackMap(trip.track || [])}
        </section>
        <section class="card">
          <div class="pairs wide">
            <div><span>Started</span><strong>${esc(stamp(trip.started_at))}</strong></div>
            <div><span>Ended</span><strong>${esc(stamp(trip.ended_at))}</strong></div>
            <div><span>Max speed</span><strong>${trip.max_speed_kmh === null ? "–" : `${num(trip.max_speed_kmh)} km/h`}</strong></div>
            <div><span>Average speed</span><strong>${trip.avg_speed_kmh === null ? "–" : `${num(trip.avg_speed_kmh)} km/h`}</strong></div>
            <div><span>Energy</span><strong>${trip.energy_kwh === null ? "–" : `${num(trip.energy_kwh, 2)} kWh`}</strong></div>
            <div><span>Pack temperature</span><strong>${trip.pack_temp_min === null ? "–" : `${num(trip.pack_temp_min, 1)}–${num(trip.pack_temp_max, 1)} °C`}</strong></div>
            <div><span>Max acceleration</span><strong>${trip.max_long_accel === null ? "–" : `${num(trip.max_long_accel, 2)} m/s²`}</strong></div>
            <div><span>Max braking</span><strong>${trip.min_long_accel === null ? "–" : `${num(Math.abs(trip.min_long_accel), 2)} m/s²`}</strong></div>
            <div><span>Max lateral</span><strong>${trip.max_lateral_accel === null ? "–" : `${num(trip.max_lateral_accel, 2)} m/s²`}</strong></div>
            <div><span>Steering</span><strong>${trip.max_steer_angle === null ? "–" : `${num(trip.max_steer_angle)}°`}</strong></div>
          </div>
          <p class="muted small-note">Energy is estimated from the state-of-charge change, not measured at the motor.</p>
        </section>`;
    }

    _chargeDetail(charge) {
      return `
        <section class="kpis small">
          ${kpi("Energy", num(charge.energy_kwh, 1), "kWh", charge.estimated ? "estimated" : "measured")}
          ${kpi("Duration", duration(charge.duration_s), "")}
          ${kpi("Peak power", charge.peak_power_kw === null ? "–" : num(charge.peak_power_kw, 1), "kW", charge.is_dc ? "DC" : "AC")}
          ${kpi("Cost", charge.cost === null ? "–" : money(charge.cost, charge.currency), "", charge.currency || "")}
        </section>
        <section class="card">
          <div class="card-head"><h2>Power curve</h2><span class="muted">recorded samples</span></div>
          ${lineChart(charge.curve || [], { valueKey: "power_kw", label: "kW" })}
        </section>
        <section class="card">
          <div class="card-head"><h2>Cost</h2><span class="muted">${charge.manual_cost ? "saved total" : "energy × the configured rate"}</span></div>
          <p class="muted small-note">What this charge actually cost you — enter 0 for a free charge. Leave it empty and save to go back to the configured rate.</p>
          <input class="gps-device" type="number" inputmode="decimal" step="0.01" min="0" data-charge-cost value="${charge.manual_cost ? esc(charge.cost) : ""}" placeholder="${charge.cost === null ? "Total paid" : esc(charge.cost)}" aria-label="Total paid for this charge">
          <button class="chip" data-save-cost>Save cost</button>
          ${charge.manual_cost ? `<button class="link" data-clear-cost>Use the rate</button>` : ""}
        </section>
        <section class="card">
          <div class="pairs wide">
            <div><span>Battery</span><strong>${charge.soc_start === null ? "–" : `${num(charge.soc_start)}% → ${num(charge.soc_end)}%`}</strong></div>
            <div><span>Range</span><strong>${charge.range_start_km === null ? "–" : `${num(charge.range_start_km)} → ${num(charge.range_end_km)} km`}</strong></div>
            <div><span>Average power</span><strong>${charge.avg_power_kw === null ? "–" : `${num(charge.avg_power_kw, 1)} kW`}</strong></div>
            <div><span>Charger drew</span><strong>${charge.energy_input_kwh === null ? "–" : `${num(charge.energy_input_kwh, 2)} kWh`}</strong></div>
            <div><span>Pack voltage</span><strong>${charge.pack_volt_min === null ? "–" : `${num(charge.pack_volt_min)}–${num(charge.pack_volt_max)} V`}</strong></div>
            <div><span>Pack temperature</span><strong>${charge.pack_temp_min === null ? "–" : `${num(charge.pack_temp_min, 1)}–${num(charge.pack_temp_max, 1)} °C`}</strong></div>
            <div><span>Measured capacity</span><strong>${charge.implied_pack_kwh === null ? "–" : `${num(charge.implied_pack_kwh, 1)} kWh`}</strong></div>
            <div><span>Coverage</span><strong>${charge.coverage === null ? "–" : `${num(charge.coverage * 100, 0)}%`}</strong></div>
            <div><span>Started</span><strong>${esc(stamp(charge.started_at))}</strong></div>
            <div><span>Ended</span><strong>${esc(stamp(charge.ended_at))}</strong></div>
          </div>
        </section>`;
    }

    _bind() {
      this.shadowRoot.querySelectorAll("[data-tab]").forEach((element) => {
        element.addEventListener("click", () => this._selectTab(element.dataset.tab));
      });
      this.shadowRoot.querySelectorAll("[data-days]").forEach((element) => {
        element.addEventListener("click", () => this._setDays(Number(element.dataset.days)));
      });
      const refresh = this.shadowRoot.querySelector("[data-refresh]");
      if (refresh) refresh.addEventListener("click", () => {
        this._cache = {};
        this._detail = null;
        this._loadMeta().then(() => this._load(true));
      });
      const back = this.shadowRoot.querySelector("[data-back]");
      if (back) back.addEventListener("click", () => { this._detail = null; this._render(); });
      this.shadowRoot.querySelectorAll("[data-kind]").forEach((element) => {
        element.addEventListener("click", () => this._openDetail(element.dataset.kind, element.dataset.id));
      });
      const setRate = this.shadowRoot.querySelector("[data-set-rate]");
      if (setRate) setRate.addEventListener("click", () => this._promptRate());
      const upload = this.shadowRoot.querySelector("[data-upload]");
      if (upload) upload.addEventListener("click", () => this._uploadZip());
      const scan = this.shadowRoot.querySelector("[data-scan]");
      if (scan) scan.addEventListener("click", () => this._scanNow());
      const folder = this.shadowRoot.querySelector("[data-edit-folder]");
      if (folder) folder.addEventListener("click", () => this._promptFolder());
      const attach = this.shadowRoot.querySelector("[data-attach-gps]");
      if (attach) attach.addEventListener("click", () => this._attachGps());
      const gpsDevice = this.shadowRoot.querySelector("[data-gps-device]");
      if (gpsDevice) gpsDevice.addEventListener("change", () => this._setGpsDevice(gpsDevice.value));
      const evcSave = this.shadowRoot.querySelector("[data-evc-save]");
      if (evcSave) evcSave.addEventListener("click", () => this._saveEvconduit());
      const evcPull = this.shadowRoot.querySelector("[data-evc-pull]");
      if (evcPull) evcPull.addEventListener("click", () => this._pullEvconduit());
      const evcClear = this.shadowRoot.querySelector("[data-evc-clear]");
      if (evcClear) evcClear.addEventListener("click", () => this._clearEvconduit());
      const saveCost = this.shadowRoot.querySelector("[data-save-cost]");
      if (saveCost) saveCost.addEventListener("click", () => this._saveChargeCost(false));
      const clearCost = this.shadowRoot.querySelector("[data-clear-cost]");
      if (clearCost) clearCost.addEventListener("click", () => this._saveChargeCost(true));
      const enable = this.shadowRoot.querySelector("[data-enable]");
      if (enable) enable.addEventListener("click", () => this._enableRecording());
      const disable = this.shadowRoot.querySelector("[data-disable]");
      if (disable) disable.addEventListener("click", () => this._disableRecording());
    }
  }

  const STYLE = `
    :host {
      --xc-primary: #4f46e5;
      --xc-primary-soft: rgba(79, 70, 229, .12);
      --xc-bg: var(--primary-background-color, #f4f4f7);
      --xc-card: var(--card-background-color, #ffffff);
      --xc-fg: var(--primary-text-color, #17171a);
      --xc-muted: var(--secondary-text-color, #6b7280);
      --xc-border: var(--divider-color, #e5e7eb);
      --xc-radius: 16px;
      display: block; min-height: 100vh; background: var(--xc-bg); color: var(--xc-fg);
      font-family: var(--paper-font-body1_-_font-family, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif);
    }
    @media (prefers-color-scheme: dark) {
      :host { --xc-primary: #8b8bf5; --xc-primary-soft: rgba(139, 139, 245, .16);
        --xc-bg: var(--primary-background-color, #0f0f14);
        --xc-card: var(--card-background-color, #17171d);
        --xc-fg: var(--primary-text-color, #f4f4f5);
        --xc-muted: var(--secondary-text-color, #9ca3af);
        --xc-border: var(--divider-color, #2a2a33); }
    }
    .wrap { max-width: 1180px; margin: 0 auto; padding: 24px 20px 40px; }
    header { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; margin-bottom: 18px; }
    h1 { font-size: 26px; line-height: 1.15; margin: 0 0 4px; font-weight: 650; letter-spacing: -.02em; }
    h2 { font-size: 15px; margin: 0; font-weight: 600; }
    p { margin: 0; }
    .muted { color: var(--xc-muted); font-size: 13px; }
    .header-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
    .chip, .icon { border: 1px solid var(--xc-border); background: var(--xc-card); color: var(--xc-fg);
      border-radius: 999px; padding: 6px 12px; font-size: 12px; cursor: pointer; }
    .chip.on { background: var(--xc-primary); border-color: var(--xc-primary); color: #fff; }
    .icon { width: 34px; height: 34px; padding: 0; font-size: 16px; }
    .tabs { display: flex; gap: 4px; padding: 4px; background: var(--xc-card);
      border: 1px solid var(--xc-border); border-radius: 12px; margin-bottom: 16px; overflow-x: auto; }
    .tab { border: 0; background: transparent; color: var(--xc-muted); padding: 8px 14px;
      font-size: 13px; border-radius: 9px; cursor: pointer; white-space: nowrap; }
    .tab.on { background: var(--xc-primary-soft); color: var(--xc-primary); font-weight: 600; }
    .kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px; }
    .kpis.small { grid-template-columns: repeat(4, minmax(0, 1fr)); }
    .kpi { background: var(--xc-card); border: 1px solid var(--xc-border); border-radius: var(--xc-radius); padding: 14px 16px; }
    .kpi-label { color: var(--xc-muted); font-size: 11px; text-transform: uppercase; letter-spacing: .07em; }
    .kpi-value { font-size: 26px; font-weight: 650; letter-spacing: -.02em; margin-top: 6px; }
    .kpi-unit { font-size: 12px; font-weight: 500; color: var(--xc-muted); margin-left: 5px; }
    .kpi-note { color: var(--xc-muted); font-size: 11px; margin-top: 4px; }
    .card { background: var(--xc-card); border: 1px solid var(--xc-border); border-radius: var(--xc-radius);
      padding: 16px; margin-bottom: 14px; }
    .card-head { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin-bottom: 10px; }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
    .grid-2 .card { margin-bottom: 14px; }
    .live { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }
    .live-item { display: flex; flex-direction: column; gap: 4px; }
    .live-label { color: var(--xc-muted); font-size: 11px; text-transform: uppercase; letter-spacing: .07em; }
    .live-item strong { font-size: 18px; font-weight: 600; }
    .chart { width: 100%; height: auto; display: block; overflow: visible; }
    .chart .grid { stroke: var(--xc-border); stroke-width: 1; }
    .chart .axis { fill: var(--xc-muted); font-size: 11px; }
    .chart .bar { fill: var(--xc-primary); opacity: .85; }
    .chart .start { fill: #16a34a; }
    .chart .end { fill: #dc2626; }
    .row { display: flex; width: 100%; align-items: center; justify-content: space-between; gap: 14px;
      background: transparent; border: 0; border-top: 1px solid var(--xc-border); padding: 11px 2px;
      text-align: left; color: inherit; cursor: pointer; font: inherit; }
    .row:first-of-type { border-top: 0; }
    .row:hover { background: var(--xc-primary-soft); border-radius: 8px; }
    .row-title { font-size: 13.5px; font-weight: 550; }
    .row-sub { font-size: 12px; color: var(--xc-muted); margin-top: 3px; }
    .row-side { text-align: right; white-space: nowrap; }
    .row-value { font-size: 14px; font-weight: 600; }
    .row-value small { font-size: 10px; color: var(--xc-muted); font-weight: 500; }
    .badge { display: inline-block; font-size: 10px; line-height: 1; padding: 3px 6px; border-radius: 6px;
      margin-left: 6px; vertical-align: 1px; background: var(--xc-primary-soft); color: var(--xc-primary); font-weight: 600; }
    .badge.dc { background: rgba(220, 38, 38, .12); color: #dc2626; }
    .badge.ac { background: rgba(22, 163, 74, .12); color: #16a34a; }
    .badge.muted { background: var(--xc-border); color: var(--xc-muted); }
    .empty { color: var(--xc-muted); font-size: 13px; padding: 18px 4px; text-align: center; }
    .empty-state { text-align: left; }
    .empty-state h2 { margin-bottom: 8px; }
    .empty-state p { color: var(--xc-muted); font-size: 13px; line-height: 1.5; }
    .loading { display: flex; align-items: center; gap: 10px; color: var(--xc-muted); font-size: 13px; padding: 18px 4px; }
    .spinner { width: 15px; height: 15px; border: 2px solid var(--xc-border); border-top-color: var(--xc-primary);
      border-radius: 50%; display: inline-block; animation: spin .8s linear infinite; }
    @keyframes spin { to { transform: rotate(360deg); } }
    .error { background: rgba(220, 38, 38, .08); border: 1px solid rgba(220, 38, 38, .3); color: #dc2626;
      padding: 10px 12px; border-radius: 10px; font-size: 13px; margin-bottom: 14px; }
    .link { border: 0; background: transparent; color: var(--xc-primary); font-size: 12px; cursor: pointer; padding: 0; }
    .highlight-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
    .highlight { background: var(--xc-primary-soft); border-radius: 12px; padding: 12px 14px; }
    .highlight span { display: block; color: var(--xc-muted); font-size: 11px; text-transform: uppercase; letter-spacing: .06em; }
    .highlight strong { display: block; font-size: 20px; margin-top: 6px; }
    .highlight small { color: var(--xc-muted); font-size: 11px; }
    .detail-head { display: flex; align-items: center; gap: 14px; margin-bottom: 14px; flex-wrap: wrap; }
    .pairs { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
    .pairs.wide { grid-template-columns: repeat(3, 1fr); }
    .pairs div { border-top: 1px solid var(--xc-border); padding-top: 9px; }
    .pairs span { display: block; color: var(--xc-muted); font-size: 11px; }
    .pairs strong { font-size: 14px; font-weight: 600; }
    .battery-now { display: flex; align-items: center; gap: 18px; }
    .ring { width: 108px; height: 108px; border-radius: 50%; flex: 0 0 auto;
      background: conic-gradient(var(--xc-primary) calc(var(--pct) * 1%), var(--xc-border) 0);
      display: grid; place-items: center; position: relative; }
    .ring::after { content: ""; position: absolute; inset: 10px; border-radius: 50%; background: var(--xc-card); }
    .ring span { position: relative; z-index: 1; font-size: 22px; font-weight: 650; }
    .battery-stats { display: grid; grid-template-columns: 1fr 1fr; gap: 10px 18px; flex: 1; }
    .battery-stats span, .tyre span { display: block; color: var(--xc-muted); font-size: 11px; }
    .battery-stats strong, .tyre strong { font-size: 14px; }
    .tyres { display: grid; grid-template-columns: 1fr 1fr; gap: 10px 18px; }
    .small-note { margin-top: 12px; font-size: 11px; line-height: 1.5; }
    .histogram { display: flex; align-items: flex-end; gap: 6px; height: 120px; margin: 8px 0 14px; }
    .hist-col { flex: 1; display: flex; flex-direction: column; align-items: center; gap: 6px; height: 100%; justify-content: flex-end; }
    .hist-bar { width: 100%; background: var(--xc-primary); opacity: .8; border-radius: 4px 4px 0 0; min-height: 3px; }
    .hist-col span { font-size: 9px; color: var(--xc-muted); }
    .months { width: 100%; border-collapse: collapse; font-size: 13px; }
    .months th { text-align: right; color: var(--xc-muted); font-size: 11px; font-weight: 500;
      text-transform: uppercase; letter-spacing: .05em; padding: 6px 8px; border-bottom: 1px solid var(--xc-border); }
    .months th:first-child, .months td:first-child { text-align: left; }
    .months td { text-align: right; padding: 9px 8px; border-bottom: 1px solid var(--xc-border); }
    .months tr:last-child td { border-bottom: 0; }
    .map { width: 100%; height: 420px; border-radius: 12px; background: var(--xc-bg); z-index: 0; }
    .map[hidden], .map-fallback[hidden] { display: none; }
    .map-legend { display: flex; gap: 16px; align-items: center; font-size: 11px; color: var(--xc-muted); margin-top: 6px; }
    @media (max-width: 860px) { .map { height: 320px; } }
    .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 5px; }
    .dot.start { background: #16a34a; } .dot.end { background: #dc2626; }
    footer { color: var(--xc-muted); font-size: 11px; text-align: center; margin-top: 8px; }
    .import-note code, .path { background: var(--xc-primary-soft); color: var(--xc-primary);
      padding: 2px 6px; border-radius: 6px; font-size: 12px; }
    .path { display: block; margin: 8px 0 10px; padding: 8px 10px; word-break: break-all; }
    .file { display: block; margin-bottom: 10px; font-size: 13px; color: var(--xc-fg); }
    .gps-device { display: block; width: 100%; margin: 8px 0 10px; padding: 8px 10px;
      border-radius: 8px; border: 1px solid var(--xc-border); background: var(--xc-card);
      color: var(--xc-fg); font-size: 13px; }
    .recording-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
    .check { display: flex; align-items: center; gap: 8px; font-size: 13px; margin: 4px 0 10px; }
    .check input { width: auto; }
    .imports .file-cell { text-align: left; max-width: 260px; overflow-wrap: anywhere; }
    .badge.warn { background: rgba(217, 119, 6, .14); color: #d97706; }
    .findings { margin: 0 0 12px; padding-left: 18px; font-size: 13px; line-height: 1.6; }
    .findings li { margin: 2px 0; }
    .flag-on { color: #d97706; }
    .flag-off { color: var(--xc-muted); }
    .flag-unknown { color: var(--xc-muted); font-style: italic; font-weight: 500; }
    .parked-row { cursor: default; }
    .parked-row:hover { background: transparent; border-radius: 0; }
    @media (max-width: 860px) {
      .kpis, .kpis.small { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .grid-2 { grid-template-columns: 1fr; }
      .live { grid-template-columns: repeat(2, 1fr); }
      .highlight-grid { grid-template-columns: 1fr; }
      .pairs, .pairs.wide { grid-template-columns: repeat(2, 1fr); }
    }
  `;

  if (!customElements.get("xpeng-cardata-panel")) {
    customElements.define("xpeng-cardata-panel", XpengCardataPanel);
  }
})();
