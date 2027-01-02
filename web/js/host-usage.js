// Settings > About, "Grid resources": turns GET /api/host (SPEC 4.3) into meter rows and the
// hint shown when the grid machine runs short. No DOM here, so tests can run it under Node.

import { size } from './dom.js';

// One hint line when the grid machine runs short, worded for where it runs.
export const PRESSURE_HINTS = {
  lima: 'Give the grid more: run `cybertron resources` in Terminal on your Mac.',
  wsl: 'Give the grid more: raise memory= or processors= in %UserProfile%\\.wslconfig on Windows, then run `wsl --shutdown` and start Cybertron again.',
  linux: 'Give the grid more memory, processors or disk on the machine it runs on, or run fewer programs at once.',
};

const fmtGb = (mb) => (mb == null ? null : `${(mb / 1024).toFixed(1)} GB`);

/** Rows {label, text, pct, hot} for the "Grid resources" meters; nulls become a dash. */
export function hostRows(host) {
  const rows = [];
  const mem = (host && host.memory) || {};
  const hot = (host && host.pressure) || {};
  rows.push({
    label: 'Memory',
    pct: mem.used_pct ?? null,
    hot: !!hot.memory,
    text: mem.total_mb == null ? '—' : `${fmtGb(mem.total_mb - mem.available_mb)} of ${fmtGb(mem.total_mb)} in use`,
  });
  const cpus = host && host.cpus;
  const load = host && Array.isArray(host.load) ? host.load : null;
  rows.push({
    label: 'CPU load',
    pct: load && cpus ? Math.min(100, Math.round((100 * load[0]) / cpus)) : null,
    hot: !!hot.cpu,
    text: load && cpus ? `${load[0].toFixed(2)} on ${cpus} CPU${cpus === 1 ? '' : 's'} (5 min: ${load[1].toFixed(2)})` : cpus ? `${cpus} CPUs` : '—',
  });
  const disks = host && Array.isArray(host.disks) ? host.disks : [];
  if (!disks.length) rows.push({ label: 'Disk', pct: null, hot: false, text: '—' });
  for (const d of disks) {
    rows.push({
      label: d.label === 'data' ? 'Data disk' : 'Disk',
      pct: d.used_pct ?? null,
      hot: !!hot.disk,
      text: d.total_gb == null ? '—' : `${size(d.free_gb * 1e9)} free of ${size(d.total_gb * 1e9)}`,
    });
  }
  return rows;
}

export function pressureHint(host) {
  const p = (host && host.pressure) || {};
  if (!p.memory && !p.disk && !p.cpu) return '';
  return PRESSURE_HINTS[host.platform] || PRESSURE_HINTS.linux;
}
