using System;
using System.Collections.Generic;
using System.Globalization;

namespace RimWorldTests;

// A new stream for each (seed, property name, case). Neither .NET's randomized
// string hashes nor changes to the order or length of other tests affect replay.
internal sealed class PropertyCase
{
    private ulong state;
    private readonly List<string> inputs = new();

    internal PropertyCase(uint seed, string name, int number)
    {
        unchecked
        {
            state = 14695981039346656037UL;
            foreach (char c in name) state = (state ^ c) * 1099511628211UL;
            state ^= ((ulong)seed << 32) | (uint)number;
        }
    }

    // SplitMix64. Overflow here is intentional, including in a checked build.
    private uint Next()
    {
        unchecked
        {
            ulong z = state += 0x9e3779b97f4a7c15UL;
            z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9UL;
            z = (z ^ (z >> 27)) * 0x94d049bb133111ebUL;
            return (uint)((z ^ (z >> 31)) >> 32);
        }
    }

    private int Draw(int low, int high)
    {
        if (low > high) throw new ArgumentOutOfRangeException(nameof(high));
        long size = (long)high - low + 1;
        long limit = (1L << 32) / size * size;
        uint value;
        do value = Next(); while (value >= limit);
        return (int)(low + value % size);
    }

    internal int Int(string name, int low, int high) => Record(name, Draw(low, high));

    internal T Pick<T>(string name, params T[] choices) =>
        Record(name, choices[Draw(0, choices.Length - 1)]);

    // Also record derived inputs and the sequence of operations for a failed test.
    internal T Record<T>(string name, T value)
    {
        inputs.Add(name + "=" + Convert.ToString(value, CultureInfo.InvariantCulture));
        return value;
    }

    internal string Inputs => string.Join(", ", inputs);
}

internal sealed class PropertySuite
{
    private readonly Dictionary<string, Action<PropertyCase>> tests = new(StringComparer.Ordinal);

    internal void Add(string name, Action<PropertyCase> check)
    {
        if (string.IsNullOrEmpty(name) || !char.IsAsciiLetter(name[0]) ||
            Array.Exists(name.ToCharArray(), c => !char.IsAsciiLetterOrDigit(c) && c != '-' && c != '_'))
            throw new ArgumentException("Use a simple property name starting with a letter.", nameof(name));
        ArgumentNullException.ThrowIfNull(check);
        tests.Add(name, check);
    }

    internal int Run(uint seed, int first, int count, string only)
    {
        if (tests.Count == 0 || (only.Length != 0 && !tests.ContainsKey(only)))
        {
            Console.Error.WriteLine("FAILED: No matching properties. Registered: " + string.Join(", ", tests.Keys));
            return 2;
        }

        foreach (var (name, check) in tests)
        {
            if (only.Length != 0 && only != name) continue;
            for (int number = first; number < first + count; number++)
            {
                var sample = new PropertyCase(seed, name, number);
                try
                {
                    check(sample);
                }
                catch (Exception error)
                {
                    Console.Error.WriteLine($"FAIL {name} seed={seed} case={number}: {error}");
                    Console.Error.WriteLine("Inputs: " + sample.Inputs);
                    Console.Error.WriteLine($"Replay: test-properties --property {name} --seed {seed} --case {number}");
                    return 1;
                }
            }
            Console.WriteLine($"PASS {name} seed={seed} cases={first}..{first + count - 1}");
        }
        return 0;
    }
}
