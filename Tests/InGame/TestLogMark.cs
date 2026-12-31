using System;
using System.Collections.Generic;
using System.Linq;
using Verse;

namespace RimWorldTests
{
    // RimWorld folds consecutive repeats into the same object and drops old entries.
    // Compare each surviving entry with its own count at the mark. An evicted entry
    // must never cancel a new one, even when the text is identical.
    internal sealed class TestLogMark
    {
        private readonly Dictionary<LogMessage, int> seen = new(ReferenceEqualityComparer.Instance);

        internal static readonly TestLogMark FromStart = new(Array.Empty<LogMessage>());

        internal TestLogMark() : this(Log.Messages) { }

        private TestLogMark(IEnumerable<LogMessage> messages)
        {
            foreach (LogMessage message in messages) seen[message] = message.repeats;
        }

        private int Added(LogMessage message, int repeats) => Math.Max(0, repeats - seen.GetValueOrDefault(message));

        // Return each changed entry once for inspecting its text. Count occurrences separately.
        internal List<LogMessage> Since() => Log.Messages.Where(m => Added(m, m.repeats) > 0).ToList();

        internal string Last(string prefix, string text)
        {
            string start = prefix + text;
            return Since().LastOrDefault(m => m.text.StartsWith(start, StringComparison.Ordinal))?.text ?? "(none)";
        }

        internal int Count(Func<LogMessage, bool> match) =>
            Log.Messages.ToList().Where(match).Sum(m => Added(m, m.repeats));

        internal int ErrorCount => Log.Messages.Where(m => m.type == LogMessageType.Error).Sum(m => Added(m, m.repeats));

        // For checks that only examine errors, avoid keeping the rest of the log alive.
        internal static TestLogMark ForErrors() => new(Log.Messages.Where(m => m.type == LogMessageType.Error));

        internal TestErrors Errors() => ErrorsUntil(ForErrors());

        // Periodic checks can use the same boundary to end one interval and start the next.
        internal TestErrors ErrorsUntil(TestLogMark end)
        {
            var errors = new List<(LogMessage, int)>();
            foreach (var (message, repeats) in end.seen)
            {
                if (message.type != LogMessageType.Error) continue;
                int count = Added(message, repeats);
                if (count > 0) errors.Add((message, count));
            }
            return new TestErrors(errors);
        }
    }

    // Count all occurrences but give each entry one line in the diagnostic sample.
    internal sealed class TestErrors(List<(LogMessage message, int count)> entries)
    {
        internal int Count { get; } = entries.Sum(e => e.count);
        internal IEnumerable<string> Lines => entries.Select(e => FirstLine(e.message));
        internal static string FirstLine(LogMessage message) => (message.text ?? "").Split('\n')[0];

        internal TestErrors Where(Func<LogMessage, bool> match) =>
            new(entries.Where(e => match(e.message)).ToList());

        internal string Describe(string when) =>
            Count + " error(s) " + when + (Count == 0 ? "" : ": " + string.Join(" | ", Lines.Take(5)));
    }
}
