using System;
using RimWorldTests;
using Verse;

// Stand-ins for the only game services the reporting helpers need.
namespace Verse
{
    internal static class ModsConfig
    {
        internal sealed record Mod(string PackageId);
        internal static Mod[] ActiveModsInLoadOrder = { new("Ludeon.RimWorld"), new("Z.Last"), new("A.First") };
    }

    internal static class Log
    {
        internal static void Message(string text) => Console.WriteLine(text);
        internal static void Warning(string text) => Console.WriteLine("WARNING " + text);
    }
}

internal static class TestReportingProgram
{
    private const string P = "[DEMO] ";

    private static string BatchId(bool pass) => pass ? " run=pair.2" : " run=pair";

    private static void Main()
    {
        TestLog.Start(P, "main", "pair", "mod", "Probe", expansions: "none");
        var checks = new TestChecks(P);
        if (!checks.Check(true, "ready", "unused") || checks.Check(false, "broken", "reason"))
            throw new Exception("Check returned the wrong verdict");
        checks.Skip("optional", "no DLC");
        checks.Finish("main", null, 2, BatchId);

        var next = new TestChecks(P);
        next.Check(true, "loaded");
        next.Finish("load", null, 0, BatchId);
        next.Finish("load", null, 3);
        next.Finish("load", "interrupted", 0);
        var wrong = new TestChecks(P);
        wrong.Check(true, "ready");
        wrong.Check(false, "broken");
        wrong.Finish("wrong", null, 0);
        wrong.Finish("wrong", null);
        new TestChecks(P).Finish("empty", null, 0);
        Log.Message(TestChecks.Abort(P, null, "missing save", 1));
        Log.Message(TestChecks.Abort(P, "remove", "missing colony"));

        ModsConfig.ActiveModsInLoadOrder = new[] { new ModsConfig.Mod("Ludeon.RimWorld") };
        TestLog.Start(P, "remove", "solo", "mod", "MissingMod");
        var plain = new TestChecks(P);
        plain.Check(true, "removed");
        plain.Finish("remove", null);

        foreach (TestOutcomes.SkipTotals style in Enum.GetValues<TestOutcomes.SkipTotals>())
        {
            TestLog.Start(P, "quoted", "solo", "mod", "MissingMod", includeMods: false);
            var outcomes = new TestOutcomes(P);
            outcomes.Record("quoted text", true, "saw FAIL: bad and SKIP: unavailable");
            outcomes.Skip("optional", "saw FAIL: expected");
            outcomes.Finish("quoted", true, "all stages ran", style);
        }

        var failed = new TestOutcomes(P);
        failed.Record("broken", false, "mentions PASS: good and SKIP: ignored");
        failed.Finish("check", true, "all stages ran", TestOutcomes.SkipTotals.Included);
        var aborted = new TestOutcomes(P);
        aborted.Record("ready", true, "yes");
        aborted.Finish("abort", false, "timeout");
        Log.Message(TestLog.Result(P, "single", true, " run=pair ticks=21 errors=0", "done"));
        TestLog.SkipScenario(P, "missing", "no expansion");
    }
}
