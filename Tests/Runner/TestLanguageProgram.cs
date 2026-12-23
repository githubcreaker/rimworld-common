using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Reflection.Emit;
using System.Runtime.CompilerServices;
using System.Runtime.Loader;
using Microsoft.Extensions.Logging;
using RimWorldTests;
using Verse;

// Tries Tests/InGame/TestLanguage.cs on a made-up mod, with the installed game's own classes but without starting the
// game. test_language.py builds and runs this with the folder of the game's DLLs and an empty folder to work in.
internal static class TestLanguageProgram
{
    private static int Main(string[] args)
    {
        AssemblyLoadContext.Default.Resolving += (context, name) =>
        {
            string path = Path.Combine(args[0], name.Name + ".dll");
            return File.Exists(path) ? context.LoadFromAssemblyPath(path) : null;
        };
        return Cases.Run(args[1]);
    }
}

internal static class Cases
{
    private const string German = "German (Deutsch)";
    private const BindingFlags Hidden = BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Instance;

    private static int failures;

    // Each wanted text must be in one problem of its own, and no other problem may be left.
    private static void Expect(string name, List<string> problems, params string[] wanted)
    {
        var left = new List<string>(problems);
        string[] missing = wanted.Where(text => !left.Remove(left.FirstOrDefault(p => p.Contains(text)))).ToArray();
        if (missing.Length == 0 && left.Count == 0) return;
        failures++;
        Console.WriteLine("FAILED " + name + "\n  missing: " + string.Join(" | ", missing) + "\n  unexpected: " + string.Join(" | ", left));
    }

    private static T Field<T>(Type type, string name) => (T)type.GetField(name, Hidden).GetValue(null);

    // In a method of its own, so that the game's classes load after Main says where they are.
    [MethodImpl(MethodImplOptions.NoInlining)]
    internal static int Run(string root)
    {
        Brutal.Logging.LogSystem.Initialize(builder => builder.AddProvider(new Lines()));
        Developer(true);
        // Made before the mods, as the game would look for its shaders in those.
        LoadedLanguage english = new LoadedLanguage("English"), german = new LoadedLanguage(German), empty = new LoadedLanguage("Danish (Dansk)");
        ModContentPack mod = Pack(Path.Combine(root, "Mod")), other = Pack(Path.Combine(root, "Other"));
        english.LoadData();
        german.LoadData();
        LanguageDatabase.defaultLanguage = english;
        Active(english, german, empty);
        Texts(mod, other, english, german);
        Injected(mod, other, german);
        StaleDefs();
        Console.WriteLine(failures == 0 ? "PASSED" : failures + " failed");
        return failures == 0 ? 0 : 1;
    }

    // Without the game's own setter, which would save the preferences.
    private static void Developer(bool on) => typeof(Prefs).GetField("data", Hidden).SetValue(null, new PrefsData { devMode = on });

    private static ModContentPack Pack(string root)
    {
        // The constructor would look for the mod among the installed ones.
        var pack = (ModContentPack)RuntimeHelpers.GetUninitializedObject(typeof(ModContentPack));
        typeof(ModContentPack).GetField("rootDirInt", Hidden).SetValue(pack, new DirectoryInfo(root));
        pack.foldersToLoadDescendingOrder = new List<string> { Path.Combine(root, "1.7"), root };
        pack.assemblies = new ModAssemblyHandler(pack);
        LoadedModManager.RunningModsListForReading.Add(pack);
        return pack;
    }

    private static void Active(LoadedLanguage english, LoadedLanguage german, LoadedLanguage empty)
    {
        List<string> Try(LoadedLanguage active, string expected)
        {
            LanguageDatabase.activeLanguage = active;
            return TestLanguage.Active("[TEST] ", "id", expected);
        }
        Expect("the wrong language", Try(english, German), "runs in English, not " + German);
        Expect("no language", Try(null, German), "runs in no language, not " + German);
        Expect("no texts of the game's own", Try(empty, empty.folderName), "CancelButton has none");
        Expect("the right language", Try(german, German));
        Expect("English when it's wanted", Try(english, "English"));
        Expect("the lines for the runner", Lines.All.Where(line => line.Contains("LANGUAGE")).ToList(),
            "[TEST] LANGUAGE active=English run=id", "[TEST] LANGUAGE active=none run=id", "[TEST] LANGUAGE active=Danish (Dansk) run=id",
            "[TEST] LANGUAGE active=" + German + " run=id", "[TEST] LANGUAGE active=English run=id");
        Expect("a mod's own key", TestLanguage.Active("[TEST] ", "id", "English", "Mod.One"));
        Expect("a missing custom key", TestLanguage.Active("[TEST] ", "id", "English", "Missing"), "Missing has none");
    }

    private static void Texts(ModContentPack mod, ModContentPack other, LoadedLanguage english, LoadedLanguage german)
    {
        LanguageDatabase.activeLanguage = german;
        Expect("keys missing on either side", TestLanguage.Keys("Mod.", new[] { "Mod.One", "Mod.Unwritten", "Mod.Placeholder" }),
            "Mod.Unwritten has no English text", "Mod.Placeholder has no English text", "Mod.Two is in English but not");
        Expect("an empty list", TestLanguage.Keys("Nothing.", new string[0]), "the list of keys is empty");
        string[] keys = { "Mod.One", "Mod.Two" };
        english.keyedReplacements.Remove("Mod.Placeholder");
        Expect("matching keys", TestLanguage.Keys("Mod.", keys));

        foreach (bool developer in new[] { true, false })
        {
            Developer(developer);
            Expect("a fallback, developer mode " + developer, TestLanguage.Fallback("Test.EnglishOnly"));
            if (("Test.EnglishOnly".Translate().RawText == "Only {0} here") == developer)
                Expect("accents only in developer mode", new List<string> { "developer mode " + developer });
        }
        Expect("a translated key", TestLanguage.Fallback("Mod.One"), "Mod.One has text in " + German);
        Expect("a key nobody has", TestLanguage.Fallback("Test.Nobody"), "Test.Nobody has no English text");
        LanguageDatabase.activeLanguage = english;
        Expect("a fallback in English", TestLanguage.Fallback("Test.EnglishOnly"), "the game runs in English");
        LanguageDatabase.activeLanguage = german;

        // Both mods translate Mod.One, and the later one wins. Mod.Two is only in the first.
        string Shown() => "Mod.One".Translate().RawText + ", " + "Mod.Two".Translate().RawText + ", " + "CancelButton".Translate().RawText;
        void Same(string name, string shown, string wanted) => Expect(name, shown == wanted ? new List<string>() : new List<string> { shown });
        const string both = "Eins vom anderen, Zwei, Abbrechen";
        Same("both mods' texts", Shown(), both);
        TestLanguage.WithOnly(other.RootDir, "Mod.", () => Same("one mod's texts", Shown(), "Eins vom anderen, Two, Abbrechen"));
        Same("after WithOnly", Shown(), both);
        try
        {
            TestLanguage.WithOnly(other.RootDir, "Mod.", () => throw new InvalidOperationException());
        }
        catch (InvalidOperationException)
        {
            Same("after an exception", Shown(), both);
        }
        using (TestLanguage.Only(mod.RootDir, "Mod."))
            Same("until disposed", Shown(), "One, Zwei, Abbrechen");
        Same("after Dispose", Shown(), both);
        try
        {
            // "Mo" isn't the folder "Mod", though its path starts the same way.
            TestLanguage.WithOnly(mod.RootDir.Substring(0, mod.RootDir.Length - 1), "Mod.", () => { });
            Expect("a folder with no texts", new List<string> { "no exception" });
        }
        catch (ArgumentException error)
        {
            Expect("a folder with no texts", new List<string> { error.Message }, "No texts with Mod.");
        }
        Same("after a folder with no texts", Shown(), both);
    }

    private static void Injected(ModContentPack mod, ModContentPack other, LoadedLanguage german)
    {
        var example = new ThingDef { defName = "Example", label = "example", description = "text" };
        DefDatabase<ThingDef>.Add(example);
        DefDatabase<ThingDef>.Add(new ThingDef { defName = "Second", label = "second" });
        var conflict = new ThingDef { defName = "Conflict", label = "original", description = "original" };
        DefDatabase<ThingDef>.Add(conflict);
        german.InjectIntoData_AfterImpliedDefs();
        if (conflict.label != "Last" || conflict.description != "Last text")
            Expect("the later mod wins", new List<string> { conflict.label + ", " + conflict.description });
        if (example.label != "Beispiel" || example.description != "Text aus 1.7")
            Expect("the game's own injection", new List<string> { example.label + ", " + example.description });
        Expect("entries that don't reach a def", TestLanguage.Injected(mod.RootDir),
            "ThingDef/Shared.xml: Conflict.label was overridden by " + other.RootDir,
            "ThingDef/Shared.xml: Conflict.description was overridden by Override.xml",
            "ThingDef/Broken.xml: ", "ThingDef/Wrong.xml: Gone.label wasn't applied: Found no Verse.ThingDef named Gone",
            "ThingDef/Wrong.xml: Example.labell wasn't applied: ", "ThingDef/Wrong.xml: Example.descriptionHyperlinks[0].label wasn't applied",
            "ThingDef/Wrong.xml: NoDot wasn't read", "ThingDef/Wrong.xml: Example.labelShort is still TODO",
            "NoSuchDef/Any.xml: Example.label isn't in a folder named after a type of def");
        Expect("entries that all reach a def", TestLanguage.Injected(Path.Combine(mod.RootDir, "1.7")));
        Expect("the winning mod", TestLanguage.Injected(other.RootDir));
        Expect("a folder with no entries", TestLanguage.Injected(Path.Combine(other.RootDir, "Empty")), "no DefInjected entries for " + German);
    }

    private static void StaleDefs()
    {
        Assembly assembly = typeof(Cache).Assembly;
        DefDatabase<ThingDef>.Clear();
        ThingDef old = new ThingDef { defName = "Stone" }, gone = new ThingDef { defName = "Gone" }, now = new ThingDef { defName = "Stone" };
        // A type of def with a parent that has the database, as a mod's own type of ThingDef.
        OwnDef oldOwn = new OwnDef { defName = "Own" }, nowOwn = new OwnDef { defName = "Own" };
        foreach (ThingDef def in new[] { old, gone, oldOwn }) DefDatabase<ThingDef>.Add(def);
        // What a change of language does to the database.
        DefDatabase<ThingDef>.Clear();
        foreach (ThingDef def in new[] { now, nowOwn }) DefDatabase<ThingDef>.Add(def);

        var mod = (ExampleMod)RuntimeHelpers.GetUninitializedObject(typeof(ExampleMod));
        var settings = new ExampleSettings();
        typeof(Mod).GetField("modSettings", Hidden).SetValue(mod, settings);
        Field<Dictionary<Type, Mod>>(typeof(LoadedModManager), "runningModClasses").Add(typeof(ExampleMod), mod);

        var places = new Dictionary<string, Action<ThingDef>>
        {
            ["Cache.field"] = d => Cache.field = d,
            ["Cache.Nested.hidden"] = Cache.Nested.Set,
            ["Cache.anything"] = d => Cache.anything = d,
            ["Cache.array[1]"] = d => Cache.array = d == null ? null : new[] { null, d },
            ["Cache.list[0]"] = d => Cache.list = d == null ? null : new List<ThingDef> { d },
            ["Cache.set[0]"] = d => Cache.set = d == null ? null : new HashSet<Def> { d },
            ["Cache.byName[0].value"] = d => Cache.byName = d == null ? null : new Dictionary<string, ThingDef> { ["a"] = d },
            ["Cache.byDef[0].key"] = d => Cache.byDef = d == null ? null : new Dictionary<ThingDef, int> { [d] = 1 },
            ["Cache.tuple.Item2"] = d => Cache.tuple = (1, d),
            ["Cache.lists.Item1[0]"] = d => Cache.lists = (new List<ThingDef> { d }, 1),
            ["Cache.own.inside"] = d => Cache.own = new Holder { inside = d },
            ["Cache.owns[0].inside"] = d => Cache.owns = new List<Holder> { new Holder { inside = d } },
            ["Cache.count.thingDef"] = d => Cache.count = new ThingDefCountClass { thingDef = d, count = 1 },
            ["Cache.call (the delegate's target).d"] = d => Cache.call = d == null ? null : () => d.defName,
            ["ExampleMod.kept"] = d => mod.kept = d,
            ["ExampleMod.modSettings.chosen"] = d => settings.chosen = d,
        };
        Expect("nothing held", TestLanguage.StaleDefs(assembly));
        foreach (var place in places)
        {
            place.Value(old);
            Expect(place.Key + " with an old def", TestLanguage.StaleDefs(assembly), place.Key + " holds ThingDef Stone, which the game no longer uses");
            place.Value(gone);
            Expect(place.Key + " with a def that's gone", TestLanguage.StaleDefs(assembly), place.Key + " holds ThingDef Gone, ");
            place.Value(now);
            Expect(place.Key + " with a current def", TestLanguage.StaleDefs(assembly));
            place.Value(null);
        }
        Cache.field = oldOwn;
        Expect("an old def of the mod's own type", TestLanguage.StaleDefs(assembly), "Cache.field holds OwnDef Own");
        Cache.field = nowOwn;
        Expect("a current def of the mod's own type", TestLanguage.StaleDefs(assembly));
        nowOwn.kept = old;
        Expect("an old def on a current one", TestLanguage.StaleDefs(assembly), "Cache.field.kept holds ThingDef Stone");
        nowOwn.kept = nowOwn;
        Expect("a current def referring to itself", TestLanguage.StaleDefs(assembly));
        Cache.field = new ThingDef { defName = "Template" };
        Expect("a def that was never in the database", TestLanguage.StaleDefs(assembly));
        Cache.field = new ThingDef { defName = null };
        Expect("a def with no name", TestLanguage.StaleDefs(assembly));
        Cache.field = null;
        Cache.list = new List<ThingDef> { now, old, gone, old };
        Expect("one line for a list", TestLanguage.StaleDefs(assembly), "Cache.list[1] holds ThingDef Stone, which the game no longer uses, and 2 more");
        Cache.list = null;
        // An object that holds itself must not go round forever.
        Cache.own = new Holder { inside = old };
        Cache.own.next = Cache.own;
        Expect("a loop", TestLanguage.StaleDefs(assembly), "Cache.own.inside holds ThingDef Stone");
        Cache.own = null;

        Expect("a class whose static constructor fails", TestLanguage.StaleDefs(Broken()), "can't read Broken.def: ");
    }

    private static Assembly Broken()
    {
        AssemblyBuilder assembly = AssemblyBuilder.DefineDynamicAssembly(new AssemblyName("Broken"), AssemblyBuilderAccess.Run);
        TypeBuilder type = assembly.DefineDynamicModule("Broken").DefineType("Broken");
        type.DefineField("def", typeof(ThingDef), FieldAttributes.Static);
        ILGenerator code = type.DefineTypeInitializer().GetILGenerator();
        code.ThrowException(typeof(InvalidOperationException));
        type.CreateType();
        return assembly;
    }
}

// What the game would write to its log.
internal sealed class Lines : ILoggerProvider, ILogger
{
    internal static readonly List<string> All = new List<string>();

    public ILogger CreateLogger(string category) => this;
    public IDisposable BeginScope<T>(T state) => null;
    public bool IsEnabled(LogLevel level) => true;
    public void Log<T>(LogLevel level, EventId id, T state, Exception error, Func<T, Exception, string> text) => All.Add(text(state, error));
    public void Dispose() { }
}

internal class OwnDef : ThingDef
{
    public ThingDef kept;
}

// Never read, as only a version with a type for T has a value.
internal static class Generic<T>
{
    public static ThingDef open = null;
}

internal class Holder
{
    public ThingDef inside;
    public Holder next;
}

internal static class Cache
{
    public static ThingDef field;
    public static object anything;
    public static ThingDef[] array;
    public static List<ThingDef> list;
    public static HashSet<Def> set;
    public static Dictionary<string, ThingDef> byName;
    public static Dictionary<ThingDef, int> byDef;
    public static (int, ThingDef) tuple;
    public static (List<ThingDef>, int) lists;
    public static Holder own;
    public static List<Holder> owns;
    public static ThingDefCountClass count;
    public static Func<string> call;
    public static int[] numbers = { 1, 2 };
    public const string Name = "Stone";

    internal static class Nested
    {
        private static ThingDef hidden;
        internal static void Set(ThingDef def) => hidden = def;
        internal static ThingDef Get() => hidden;
    }
}

internal class ExampleSettings : ModSettings
{
    public ThingDef chosen;
}

internal class ExampleMod : Mod
{
    public ThingDef kept;
    public ExampleMod(ModContentPack content) : base(content) { }
}
