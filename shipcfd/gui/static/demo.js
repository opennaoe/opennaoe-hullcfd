// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
window.startShipCFD({
  demo: true,
  state: async () => ({}),
  prepare: async input => ({revision: "demo", runs: input.fn_sweep.map(value => ({method: input.method, Fn: input.speed_unit === "m/s" ? (input.length === null ? null : value / Math.sqrt(9.81 * input.length)) : value, U: input.speed_unit === "m/s" ? value : input.length === null ? null : value * Math.sqrt(9.81 * input.length), run_id: null, draught: input.draught}))})
});
