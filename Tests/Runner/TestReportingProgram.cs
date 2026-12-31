using System;
using System.Collections.Generic;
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

    internal enum LogMessageType { Message, Warning, Error }

    // Value equality deliberately makes distinct entries with identical text compare equal.
    internal sealed record LogMessage(LogMessageType type, string text)
    {
        internal int repeats = 1;
    }

    internal static class Log
    {
        internal static readonly List<LogMessage> Messages = new();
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
        CheckLogMarks();
    }

    private static void CheckLogMarks()
    {
        var old = new LogMessage(LogMessageType.Error, "old") { repeats = 8 };
        var folded = new LogMessage(LogMessageType.Error, "error\nstack") { repeats = 2 };
        Log.Messages.AddRange([old, folded]);
        var run = new TestLogMark();
        Console.WriteLine($"startup={TestLogMark.FromStart.ErrorCount} new={run.ErrorCount}");

        folded.repeats++;
        var stage = TestLogMark.ForErrors();
        folded.repeats += 2;
        Log.Messages.Remove(old);
        Console.WriteLine($"folded={run.ErrorCount} entries={run.Since().Count} first={run.ErrorsUntil(stage).Count} next={stage.ErrorCount}");
        var checks = new TestChecks(P);
        checks.Check(true, "ready");
        checks.Finish("repeats", null, run.ErrorCount);

        Log.Messages.Clear();
        Console.WriteLine($"evicted={run.ErrorCount}");
        Log.Messages.Add(new LogMessage(LogMessageType.Error, "old") { repeats = 8 });
        Log.Messages.Add(new LogMessage(LogMessageType.Message, "tag McKay"));
        var warning = new LogMessage(LogMessageType.Warning, "warning") { repeats = 7 };
        Log.Messages.Add(warning);
        Console.WriteLine($"replacement={run.ErrorCount} missing={run.Last("tag ", "Kay")}");
        var second = new TestLogMark();
        warning.repeats++;
        Console.WriteLine($"repeated warning={second.Count(m => m.type == LogMessageType.Warning)} errors={second.ErrorCount}");
        Log.Messages.Add(new LogMessage(LogMessageType.Message, "tag Kay first"));
        Log.Messages.Add(new LogMessage(LogMessageType.Message, "tag Kay last"));
        Log.Messages.Add(new LogMessage(LogMessageType.Error, "old") { repeats = 8 });
        Log.Messages.Add(new LogMessage(LogMessageType.Error, "other\ndetails"));
        Console.WriteLine($"new={second.ErrorCount} last={second.Last("tag ", "Kay")} warnings={run.Count(m => m.type == LogMessageType.Warning)}");
        var errors = run.Errors();
        Log.Messages.Clear();
        Console.WriteLine(errors.Describe("during run"));
        Console.WriteLine(errors.Where(m => m.text != "old").Describe("unexpected"));
        Console.WriteLine(errors.Where(m => false).Describe("unexpected"));

        // A separate check owns the middle interval. Its errors must not hide earlier or later ones.
        var before = TestLogMark.ForErrors();
        var shared = new LogMessage(LogMessageType.Error, "same");
        Log.Messages.Add(shared);
        var middle = TestLogMark.ForErrors();
        shared.repeats += 3;
        var after = TestLogMark.ForErrors();
        Log.Messages.Clear();
        Log.Messages.Add(new LogMessage(LogMessageType.Error, "later"));
        Console.WriteLine($"outside={before.ErrorsUntil(middle).Count + after.ErrorCount} inside={middle.ErrorsUntil(after).Count}");

        // Unchanged older entries stay in the log. They mustn't pass for new messages or appear in the error sample.
        Log.Messages.Clear();
        Log.Messages.Add(new LogMessage(LogMessageType.Message, "tag stale"));
        Log.Messages.Add(new LogMessage(LogMessageType.Error, "stale error"));
        var recent = new TestLogMark();
        Log.Messages.Add(new LogMessage(LogMessageType.Warning, "new warning"));
        Log.Messages.Add(new LogMessage(LogMessageType.Error, "first\ndetails"));
        Log.Messages.Add(new LogMessage(LogMessageType.Error, "second"));
        Console.WriteLine($"since={recent.Since().Count} stale={recent.Last("tag ", "stale")}");
        Console.WriteLine(recent.ErrorsUntil(new TestLogMark()).Describe("beside older entries"));

        Log.Messages.Clear();
        for (int i = 0; i < 6; i++) Log.Messages.Add(new LogMessage(LogMessageType.Error, "error " + i));
        Console.WriteLine(TestLogMark.FromStart.Errors().Describe("in sample"));
    }
}
