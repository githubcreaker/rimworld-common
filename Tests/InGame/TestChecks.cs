using System;
using Verse;

namespace RimWorldTests
{
    // One counter per scenario. A plain loader can use these checks without linking TestBatch.
    internal sealed class TestChecks(string prefix)
    {
        private int checks;
        private int failures;

        internal bool Check(bool ok, string name, string detail = null)
        {
            checks++;
            if (ok)
                Log.Message(prefix + "PASS " + name);
            else
            {
                failures++;
                Log.Warning(prefix + "FAIL " + name + (detail == null ? "" : " (" + detail + ")"));
            }
            return ok;
        }

        internal void Skip(string name, string reason) => Log.Message(prefix + "SKIP " + name + ": " + reason);

        private static string Totals(int checks, int failures, int? errors, string abortReason) =>
            " checks=" + checks + " failed=" + failures + (errors.HasValue ? " errors=" + errors : "")
            + (abortReason != null ? " aborted: " + abortReason : checks == 0 && errors.HasValue ? " no checks ran" : "");

        internal static string Abort(string prefix, string scenario, string reason, int? errors = null) =>
            TestLog.Result(prefix, scenario, false, Totals(0, 0, errors, reason));

        internal void Finish(string scenario, string abortReason, int? errors = null, Func<bool, string> resultId = null)
        {
            bool pass = abortReason == null && failures == 0 && errors.GetValueOrDefault() == 0 && checks > 0;
            Log.Message(TestLog.Result(prefix, scenario, pass,
                resultId?.Invoke(pass) + Totals(checks, failures, errors, abortReason)));
        }
    }

    // The TEST format counts outcomes directly. A detail can itself contain " FAIL: " or " SKIP: ".
    internal sealed class TestOutcomes(string prefix)
    {
        private int tests;
        private int failed;
        private int skipped;

        internal void Record(string name, bool pass, string detail)
        {
            tests++;
            if (!pass) failed++;
            TestLog.Test(prefix, name, pass, detail);
        }

        internal void Skip(string name, string reason)
        {
            skipped++;
            Log.Message(prefix + "TEST " + name + " SKIP: " + reason);
        }

        // Older summaries either omit skips, report them separately or also include them in tests=.
        internal enum SkipTotals { Omit, Separate, Included }

        internal void Finish(string scenario, bool completed, string reason, SkipTotals skips = SkipTotals.Omit)
        {
            int total = skips == SkipTotals.Included ? tests + skipped : tests;
            string fields = " tests=" + total + " failed=" + failed;
            if (skips != SkipTotals.Omit) fields += " skipped=" + skipped;
            Log.Message(TestLog.Result(prefix, scenario, completed && failed == 0, fields, reason));
        }
    }
}
