#!/usr/bin/env bash
# Render the battle and load measurements from the Old Wounds harness.
set -eu
RESULTS=$1
config=$2
shift 2
SCENARIOS=("$@")

# The load runs' results: each one's LOAD line as a table, the median of each measure with Old Wounds and without, and
# the probe run's timing of Old Wounds' own code in the load and the tooltips.
perf_load_report() {
  local config=$1 scenario
  {
    for scenario in "${SCENARIOS[@]}"; do
      case "$scenario" in perf-load-*) ;; *) continue ;; esac
      LC_ALL=C grep -a -o -E '\[OWTEST\] (LOAD|LOADPROBE) .*' "$RESULTS/$config-$scenario.log" 2>/dev/null || true
    done
    # The game's start in every run of the benchmark, battle runs included.
    for scenario in "${SCENARIOS[@]}"; do
      case "$scenario" in perf-on-* | perf-off-*) ;; *) continue ;; esac
      LC_ALL=C grep -a -o -E '\[OWTEST\] PERF .*' "$RESULTS/$config-$scenario.log" 2>/dev/null | tail -n 1 || true
    done
  } | LC_ALL=C awk -v config="$config" '
    function median(list,   n, a, i, j, t) {
      n = split(list, a, " "); if (n == 0) { lo = hi = 0; return 0 }
      for (i = 1; i <= n; i++) for (j = i + 1; j <= n; j++) if (a[j] + 0 < a[i] + 0) { t = a[i]; a[i] = a[j]; a[j] = t }
      lo = a[1]; hi = a[n]
      return n % 2 ? a[(n + 1) / 2] : (a[n / 2] + a[n / 2 + 1]) / 2
    }
    # A measure with Old Wounds and without: the medians, the difference and the ranges.
    function compare(name, on, off,   a, z, ra, rz, share) {
      a = median(on); ra = sprintf("%.1f to %.1f", lo, hi); z = median(off); rz = sprintf("%.1f to %.1f", lo, hi)
      share = ""; if (z != 0) share = sprintf(" (%+.1f%%)", 100 * (a - z) / z)
      printf "  %-22s %12.2f %12.2f %+12.2f%-9s  %-20s %s\n", name, a, z, a - z, share, ra, rz
    }
    { sub(/^.*\[OWTEST\] /, ""); delete f; for (i = 2; i <= NF; i++) { k = index($i, "="); if (k) f[substr($i, 1, k - 1)] = substr($i, k + 1) } }
    $1 == "PERF" { if (f["startup_ms"] != "") startup[f["oldwounds"]] = startup[f["oldwounds"]] " " f["startup_ms"]; next }
    $1 == "LOADPROBE" && $2 == "total" { for (k in f) total[k] = f[k]; next }
    $1 == "LOADPROBE" { probes[++np] = sprintf("    %-56s %8s calls %9.2f ms", f["method"], f["calls"], f["ms"]); next }
    $1 == "LOAD" {
      n++; for (k in f) run[n, k] = f[k]
      mode = f["oldwounds"]
      if (mode == "probe") next
      startup[mode] = startup[mode] " " f["startup_ms"]
      for (k in f) values[mode, k] = values[mode, k] " " f[k]
      states[f["state"]]++; saves[mode] = f["save"] " (" f["save_kb"] " KB)"
    }
    END {
      if (!n) { print "\n  (no load results)"; exit }
      printf "\nLoading and tooltips (%s): %s with Old Wounds, %s without\n", config, saves["on"], saves["off"]
      printf "  %-12s %-5s %10s %8s %9s %8s %7s %7s %6s %9s %8s %7s %6s %9s %8s %8s %9s\n", "run", "OW", "startup ms", "load ms", "loaded MB",
        "heap MB", "hediffs", "causes", "chars", "first us", "first B", "tip us", "tip B", "frame us", "kept us", "held KB", "cached KB"
      for (i = 1; i <= n; i++)
        printf "  %-12s %-5s %10s %8s %9s %8s %7s %7s %6s %9s %8s %7s %6s %9s %8s %8s %9s\n", substr(run[i, "scenario"], 6), run[i, "oldwounds"],
          run[i, "startup_ms"], run[i, "load_ms"], run[i, "heap_at_load_mb"], run[i, "heap_mb"], run[i, "hediffs"], run[i, "causes"], run[i, "tip_chars"],
          run[i, "tip_first_us"], run[i, "tip_first_b"], run[i, "tip_us"], run[i, "tip_b"], run[i, "tip_frame_us"], run[i, "tip_kept_us"], run[i, "causes_kb"],
          run[i, "cached_kb"]
      s = 0; for (b in states) s++
      if (s > 1) print "\n  The colonies loaded with Old Wounds and without differ: compare with care."
      printf "\n  Medians:%17s %12s %12s %21s  %-20s %s\n", "", "with OW", "without", "difference", "range with OW", "range without"
      compare("startup_ms (all runs)", startup["on"], startup["off"])
      nk = split("load_ms heap_at_load_mb heap_mb tip_chars tip_first_us tip_first_b tip_us tip_b tip_frame_us tip_frame_b tip_kept_us tip_kept_b", keys, " ")
      for (k = 1; k <= nk; k++) compare(keys[k], values["on", keys[k]], values["off", keys[k]])
      printf "\n  After every tooltip was shown, the %s causes held %.1f KB, %.1f KB of it the texts they cache once shown.\n",
        median(values["on", "all_causes"]), median(values["on", "causes_kb"]), median(values["on", "cached_kb"])
      if ("load_ms" in total) {
        for (i = 1; i <= n; i++) if (run[i, "oldwounds"] == "probe") {
          pl = run[i, "load_ms"]; pw = run[i, "hediffs"]; pc = run[i, "tip_calls"]; pt = run[i, "tip_us"]; pf = run[i, "tip_frame_us"]
        }
        ps = pc ? 1000 * total["single_tooltips_ms"] / pc : 0; pp = pc ? 1000 * total["frame_tooltips_ms"] / pc : 0
        printf "\n  Old Wounds\047 own code, timed in the probe run: %s ms of the load\047s %s ms (%.2f%%); %s ms in the %s first tooltips;\n",
          total["load_ms"], pl, pl ? 100 * total["load_ms"] / pl : 0, total["first_tooltips_ms"], pw
        printf "  %.2f us of each later tooltip\047s %s us (%.0f%%), and %.2f us of each frame\047s %s us (%.0f%%), %s us a call of it the timers\047 own.\n",
          ps, pt, pt ? 100 * ps / pt : 0, pp, pf, pf ? 100 * pp / pf : 0, total["timer_us"]
        print "  By patch method:"
        for (i = 1; i <= np; i++) print probes[i]
      }
    }'
}

# The benchmark's results: each run's PERF line, with the game's peak memory from wait4, as a table; the median
# of each measure with Old Wounds and without, over the runs that played the same battle; and the probe run's timing of
# Old Wounds' own code.
perf_report() {
  local config=$1 scenario log rss
  {
    for scenario in "${SCENARIOS[@]}"; do
      case "$scenario" in perf-on-* | perf-off-* | perf-probe) ;; *) continue ;; esac
      log="$RESULTS/$config-$scenario.log"
      rss=$(LC_ALL=C awk '/maximum resident set size/ { print $1 }' "$RESULTS/stdout-$config-$scenario.txt" 2>/dev/null | tail -n 1)
      LC_ALL=C grep -a -o -E '\[OWTEST\] PERF .*' "$log" 2>/dev/null | tail -n 1 | sed -E "s/\$/ peak_rss_mb=$(LC_ALL=C awk -v b="${rss:-0}" 'BEGIN { printf "%.1f", b / 1048576 }')/"
      LC_ALL=C grep -a -o -E '\[OWTEST\] PROBE .*' "$log" 2>/dev/null || true
    done
  } | LC_ALL=C awk -v config="$config" '
    # The median of a list of numbers; lo and hi get the smallest and the largest.
    function median(list,   n, a, i, j, t) {
      n = split(list, a, " "); if (n == 0) { lo = hi = 0; return 0 }
      for (i = 1; i <= n; i++) for (j = i + 1; j <= n; j++) if (a[j] + 0 < a[i] + 0) { t = a[i]; a[i] = a[j]; a[j] = t }
      lo = a[1]; hi = a[n]
      return n % 2 ? a[(n + 1) / 2] : (a[n / 2] + a[n / 2 + 1]) / 2
    }
    function range(from, to) { return sprintf("%.1f to %.1f", from, to) }
    { sub(/^.*\[OWTEST\] /, ""); delete f; for (i = 2; i <= NF; i++) { k = index($i, "="); if (k) f[substr($i, 1, k - 1)] = substr($i, k + 1) } }
    $1 == "PROBE" && $2 == "total" { for (k in f) total[k] = f[k]; next }
    $1 == "PROBE" { probes[++np] = sprintf("    %-56s %8s calls %9.2f ms", f["method"], f["calls"], f["ms"]); next }
    $1 == "PERF" {
      n++; for (k in f) run[n, k] = f[k]
      if (f["oldwounds"] != "probe") { b = f["battle"]; if (f["oldwounds"] == "on") on[b]++; else off[b]++ }
    }
    END {
      if (!n) { print "\n  (no benchmark results)"; exit }
      parts = split(run[1, "chunks_ms"], chunks, ","); chunk = parts ? run[1, "ticks"] / parts : 0
      # The battle to compare on: the one played most often both ways.
      for (b in on) if (b in off) { s = (on[b] < off[b] ? on[b] : off[b]) * 1000 + on[b] + off[b]; if (s > best) { best = s; chosen = b } }
      for (i = 1; i <= n; i++) if (run[i, "battle"] == chosen) { split(run[i, "trace"], chosenTrace, ","); break }
      split("wall_ms cpu_ms alloc_mb heap_start_mb heap_growth_mb heap_end_mb working_set_start_mb peak_rss_mb save_kb save_ms", keys, " ")
      printf "\nBenchmark (%s): %s fighters, %s ticks\n", config, run[1, "fighters"], run[1, "ticks"]
      printf "  %-10s %-5s %8s %8s %9s %8s %9s %8s %8s %8s %7s  %s\n", "run", "OW", "wall ms", "cpu ms", "alloc MB", "heap MB", "start MB", "peak MB", "causes", "held KB", "save KB", "battle"
      for (i = 1; i <= n; i++) {
        mode = run[i, "oldwounds"]; same = run[i, "battle"] == chosen; note = ""
        if (!same && chosen != "") {
          m = split(run[i, "trace"], trace, ","); for (j = 1; j <= m && trace[j] == chosenTrace[j]; j++) {}
          note = j == 1 ? "  (another battle from the start)" : sprintf("  (another battle from tick %d to %d)", (j - 2) * chunk, (j - 1) * chunk)
        }
        printf "  %-10s %-5s %8s %8s %9s %8s %9s %8s %8s %8s %7s  %s%s\n", substr(run[i, "scenario"], 6), mode, run[i, "wall_ms"], run[i, "cpu_ms"],
          run[i, "alloc_mb"], run[i, "heap_end_mb"], run[i, "working_set_start_mb"], run[i, "peak_rss_mb"], run[i, "causes"], run[i, "causes_kb"],
          run[i, "save_kb"], run[i, "battle"], note
        if (!same || mode == "probe") { if (mode != "probe") left++; continue }
        for (k = 1; k <= 10; k++) values[mode, keys[k]] = values[mode, keys[k]] " " run[i, keys[k]]
        count[mode]++
        if (mode == "on") { causes = run[i, "causes"]; held = run[i, "causes_kb"]; insave = run[i, "save_causes_kb"] }
      }
      if (chosen == "") print "\n  No battle was played both with Old Wounds and without: nothing to compare."
      else {
      printf "\n  Medians of the %d runs with Old Wounds and %d without that played the same battle", count["on"], count["off"]
      print left ? " (" left " that played another are left out):" : ":"
      printf "  %-22s %12s %12s %21s  %-22s %s\n", "", "with OW", "without", "difference", "range with OW", "range without"
      for (k = 1; k <= 10; k++) {
        a = median(values["on", keys[k]]); ra = range(lo, hi); z = median(values["off", keys[k]]); rz = range(lo, hi)
        share = ""; if (z != 0) share = sprintf(" (%+.1f%%)", 100 * (a - z) / z)
        printf "  %-22s %12.1f %12.1f %+12.1f%-9s  %-22s %s\n", keys[k], a, z, a - z, share, ra, rz
      }
      printf "\n  Old Wounds kept %s causes, holding %s KB of memory and %s KB of the save.\n", causes, held, insave
      }
      if ("ticks_ms" in total) {
        for (i = 1; i <= n; i++) if (run[i, "oldwounds"] == "probe") { pw = run[i, "wall_ms"]; ps = run[i, "save_ms"] }
        printf "\n  Old Wounds\047 own code, timed in the probe run: %s ms of the battle\047s %s ms (%.2f%%), in %s calls,\n", total["ticks_ms"], pw,
          pw ? 100 * total["ticks_ms"] / pw : 0, total["calls"]
        printf "  about %s ms of it the timers\047 own; and %s ms of the save\047s %s ms. By patch method:\n", total["timer_cost_ms"], total["save_ms"], ps
        for (i = 1; i <= np; i++) print probes[i]
      }
    }'
}
perf_report "$config"
perf_load_report "$config"
