// Every time the dashboard shows goes through here (#170). The API sends UTC
// with a zone; these print it in the viewer's zone, in one format:
//   2026-12-24 15:45        date and time (":07" with seconds)
//   15:45:07                clock only, in log lines
//   42m ago                 recent events, with the full time on hover
// fmtFull (the hover text) names the zone and gives UTC too.

const pad = (n) => String(n).padStart(2, "0");
const date = (v) => (v instanceof Date ? v : new Date(v));

export function fmtClock(v) {
  const d = date(v);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function fmtDateTime(v, { seconds = false } = {}) {
  const d = date(v);
  if (isNaN(d)) return "—";
  const day = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  return `${day} ${seconds ? fmtClock(d) : fmtClock(d).slice(0, 5)}`;
}

// The viewer's zone at that moment, e.g. "GMT+5:30", "UTC", "GMT-4" (so DST shows).
export function zoneName(v = new Date()) {
  const part = new Intl.DateTimeFormat("en-GB", { timeZoneName: "short" })
    .formatToParts(date(v)).find((p) => p.type === "timeZoneName");
  return part ? part.value : "local time";
}

export function fmtFull(v) {
  const d = date(v);
  if (isNaN(d)) return "";
  const zone = zoneName(d);
  const local = `${fmtDateTime(d, { seconds: true })} ${zone}`;
  return zone === "UTC" ? local : `${local} · ${d.toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

export function fmtAgo(v, now = Date.now()) {
  const s = Math.floor((now - date(v)) / 1000);
  if (isNaN(s)) return "—";
  if (s < 0) return fmtIn(v, now);
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

export function fmtIn(v, now = Date.now()) {
  const s = Math.ceil((date(v) - now) / 1000);
  if (s <= 0) return "now";
  if (s < 60) return `in ${s}s`;
  const m = Math.round(s / 60);
  if (m < 60) return `in ${m}m`;
  if (m < 1440) return `in ${Math.floor(m / 60)}h ${m % 60}m`;
  return `in ${Math.floor(m / 1440)}d`;
}

// Elapsed time between two timestamps, e.g. "1m 12s". "—" if not finished yet.
export function fmtDuration(start, end) {
  if (!start || !end) return "—";
  const s = Math.round((date(end) - date(start)) / 1000);
  if (isNaN(s) || s < 0) return "—";
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
}

const HALF_DAY = 12 * 3600 * 1000;

// Deploy log lines start with a UTC clock and no date: "22:41:58 text"
// (deployer.py _DeployLog.emit). The deploy's created_at gives the date: the
// first line is written just after it and the clock only moves forward, so a
// clock that jumps back by more than half a day means UTC midnight passed.
// That holds while no deploy waits or stalls 12 hours between two lines; the
// build timeout is far below that. Works the same on logs stored long ago.
// A line with no clock (wrapped build output) is left as it is.
export function localDeployLog(lines, createdAt) {
  let prev = date(createdAt);
  if (!createdAt || isNaN(prev)) return lines;
  return lines.map((line) => {
    const m = /^(\d\d):(\d\d):(\d\d)(?= |$)/.exec(line);
    if (!m) return line;
    let t = Date.UTC(prev.getUTCFullYear(), prev.getUTCMonth(), prev.getUTCDate(), +m[1], +m[2], +m[3]);
    if (prev - t > HALF_DAY) t += 2 * HALF_DAY;
    prev = new Date(t);
    return fmtClock(prev) + line.slice(8);
  });
}

// Runtime and worker logs: docker puts a full UTC timestamp on each line
// ("2026-12-24T10:15:00.123456789Z text"), so the date is known.
export function localRuntimeLog(text) {
  return text.replace(/^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z(?= |$)/gm,
    (_, t) => fmtDateTime(t + "Z", { seconds: true }));
}
