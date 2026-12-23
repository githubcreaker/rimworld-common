using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Text.RegularExpressions;
using System.Xml.Linq;
using RimWorld.IO;
using Verse;

namespace RimWorldTests
{
    // Checks of a mod's languages in the running game. Each returns its problems, and an empty list when all is well.
    // A `folder` is a mod's root, such as ModContentPack.RootDir, or any folder in it.
    internal static class TestLanguage
    {
        // The game has text for this key in every language it comes with.
        private const string GameKey = "CancelButton";

        private const BindingFlags Declared = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.DeclaredOnly;

        // Which language the game really runs in. With a name it doesn't know, it starts in English and logs nothing.
        // The runner reads the line this logs, so call it after any change of language the scenario makes.
        internal static List<string> Active(string prefix, string runId, string expected, string languageKey = GameKey)
        {
            var problems = new List<string>();
            LoadedLanguage language = LanguageDatabase.activeLanguage;
            Log.Message(prefix + "LANGUAGE active=" + (language?.folderName ?? "none") + " run=" + runId);
            if (language?.folderName != expected)
                problems.Add("the game runs in " + (language?.folderName ?? "no language") + ", not " + expected);
            else if (!language.HaveTextForKey(languageKey))
                problems.Add("the texts in " + expected + " aren't loaded: " + languageKey + " has none");
            return problems;
        }

        // The keys the mod uses and the ones in its English files, in both directions.
        internal static List<string> Keys(string prefix, IEnumerable<string> list)
        {
            LoadedLanguage english = LanguageDatabase.defaultLanguage;
            var expected = new HashSet<string>(list);
            var problems = expected.Where(key => !english.HaveTextForKey(key)).Select(key => key + " has no English text").ToList();
            problems.AddRange(english.keyedReplacements.Keys
                .Where(key => key.StartsWith(prefix, StringComparison.Ordinal) && !expected.Contains(key))
                .Select(key => key + " is in English but not in the list of keys"));
            if (expected.Count == 0)
                problems.Add("the list of keys is empty");
            return problems;
        }

        // A key that only the tests have, in English alone, shows its English text in another language.
        internal static List<string> Fallback(string key)
        {
            var problems = new List<string>();
            LoadedLanguage language = LanguageDatabase.activeLanguage;
            if (language == LanguageDatabase.defaultLanguage)
                problems.Add("the game runs in English, so " + key + " can't show the fallback");
            else if (language.HaveTextForKey(key))
                problems.Add(key + " has text in " + language.folderName + ", so it can't show the fallback");
            if (!LanguageDatabase.defaultLanguage.TryGetTextFromKey(key, out TaggedString english))
                problems.Add(key + " has no English text");
            if (problems.Count > 0) return problems;

            string wanted = english.RawText;
            if (Prefs.DevMode)
            {
                // With developer mode on, the game puts accents on a text it shows in English.
                MethodInfo accents = typeof(Translator).GetMethod("PseudoTranslated", BindingFlags.NonPublic | BindingFlags.Static);
                if (accents == null)
                {
                    problems.Add("can't tell what " + key + " should show, as the game has no Translator.PseudoTranslated");
                    return problems;
                }
                wanted = (string)accents.Invoke(null, new object[] { wanted });
            }
            string shown = key.Translate().RawText;
            if (shown != wanted)
                problems.Add(key + " shows \"" + shown + "\", not \"" + wanted + "\"");
            return problems;
        }

        // Every DefInjected entry in the folder, for the language the game runs in, reached its def.
        internal static List<string> Injected(string folder)
        {
            var problems = new List<string>();
            LoadedLanguage language = LanguageDatabase.activeLanguage;
            var read = new HashSet<(ModContentPack, string)>();
            // The game records only the file name. Check later files of the same name in load order too.
            var checkedFiles = new Dictionary<(Type, string), Dictionary<string, string>>();
            int entries = 0;
            foreach (Tuple<VirtualDirectory, ModContentPack, string> source in language.AllDirectories)
            {
                VirtualDirectory injected = source.Item1.GetDirectory("DefInjected");
                if (!injected.Exists) continue;
                foreach (VirtualDirectory types in injected.GetDirectories("*", SearchOption.TopDirectoryOnly))
                {
                    DefInjectionPackage package = null;
                    // The game also accepts one letter too many, as in "ThingDefs".
                    Type type = GenTypes.GetTypeInAnyAssembly(types.Name)
                        ?? (types.Name.Length > 3 ? GenTypes.GetTypeInAnyAssembly(types.Name.Substring(0, types.Name.Length - 1)) : null);
                    if (type != null)
                        package = language.defInjections.FirstOrDefault(p => p.defType == type);
                    foreach (VirtualFile file in types.GetFiles("*.xml", SearchOption.AllDirectories))
                    {
                        // The same file in a load folder with a lower priority isn't read.
                        if (!read.Add((source.Item2, file.FullPath.Substring(source.Item3.Length))))
                            continue;
                        bool ours = Inside(file.FullPath, folder);
                        if (!checkedFiles.TryGetValue((type, file.Name), out var checkedKeys))
                        {
                            if (!ours) continue;
                            checkedFiles[(type, file.Name)] = checkedKeys = new Dictionary<string, string>();
                        }
                        string where = types.Name + "/" + file.Name + ": ";
                        try
                        {
                            foreach (XElement entry in XDocument.Parse(file.ReadAllText()).Root.Elements())
                            {
                                string name = entry.Name == "rep" ? entry.Element("path")?.Value ?? "" : entry.Name.ToString();
                                string key = name.Replace("]", "").Replace('[', '.');
                                if (checkedKeys.Remove(key, out string previous))
                                    problems.Add(previous + " was overridden by " + file.FullPath);
                                if (!ours) continue;
                                entries++;
                                if (Unapplied(package, key, file.Name) is string problem)
                                    problems.Add(where + name + " " + problem);
                                else
                                    checkedKeys[key] = where + name;
                            }
                        }
                        catch (System.Xml.XmlException error)
                        {
                            if (ours) problems.Add(where + error.Message);
                        }
                    }
                }
            }
            if (entries == 0 && problems.Count == 0)
                problems.Add("no DefInjected entries for " + language.folderName + " in " + folder);
            return problems;
        }

        private static string Unapplied(DefInjectionPackage package, string key, string file)
        {
            if (package == null) return "isn't in a folder named after a type of def";
            // The game can rename a def from an older version.
            DefInjectionPackage.DefInjection entry = package.injections.Values.FirstOrDefault(i => i.nonBackCompatiblePath == key);
            if (entry == null) return "wasn't read, or another entry took its place";
            if (entry.fileSource != file) return "was overridden by " + entry.fileSource;
            if (entry.isPlaceholder) return "is still TODO";
            if (entry.injected) return null;
            string reason = package.loadErrors.FirstOrDefault(e => e.Contains(entry.path));
            return "wasn't applied" + (reason == null ? "" : ": " + reason);
        }

        // Runs the action with the Keyed texts from one folder alone, so that a translation the mod ships can't change
        // the result. Of the keys with the prefix, those from elsewhere show in English meanwhile.
        internal static void WithOnly(string folder, string prefix, Action action)
        {
            using (Only(folder, prefix)) action();
        }

        // The same until it's disposed, for checks that take several frames.
        internal static IDisposable Only(string folder, string prefix)
        {
            LoadedLanguage language = LanguageDatabase.activeLanguage;
            Dictionary<string, LoadedLanguage.KeyedReplacement> all = language.keyedReplacements;
            bool Ours(string key) => key.StartsWith(prefix, StringComparison.Ordinal);
            var kept = all.Where(text => !Ours(text.Key) || Inside(text.Value.fileSourceFullPath, folder)).ToDictionary(text => text.Key, text => text.Value);
            if (!kept.Keys.Any(Ours))
                throw new ArgumentException("No texts with " + prefix + " for " + language.folderName + " in " + folder);
            language.keyedReplacements = kept;
            return new Restore(() => language.keyedReplacements = all);
        }

        private sealed class Restore : IDisposable
        {
            private readonly Action action;

            internal Restore(Action action) => this.action = action;

            public void Dispose() => action();
        }

        private static bool Inside(string path, string folder)
        {
            string Plain(string p) => Path.GetFullPath(p).Replace('\\', '/').TrimEnd('/') + "/";
            return path != null && Plain(path).StartsWith(Plain(folder), StringComparison.OrdinalIgnoreCase);
        }

        // Defs the mod still holds after a change of language. The change loads every def again in the same process, but
        // runs no startup code and makes no Mod object again, so what they kept is no longer what the game uses.
        // Looks in the static fields, Mod and ModSettings of the mod, and from there in the mod's own objects and in
        // collections, tuples and delegates. Of the game's objects it reads only the fields that hold a def directly.
        internal static List<string> StaleDefs(Assembly assembly)
        {
            var found = new Dictionary<string, (string Message, int More)>();
            var problems = new List<string>();
            var seen = new HashSet<object>(ReferenceEqualityComparer.Instance);
            var waiting = new Queue<(object Value, string Path)>();

            void Read(FieldInfo field, object owner, string path)
            {
                try
                {
                    waiting.Enqueue((field.GetValue(owner), path + "." + field.Name));
                }
                catch (Exception error)
                {
                    // Such as a static constructor that fails. Its fields could hold anything.
                    problems.Add("can't read " + path + "." + field.Name + ": " + (error.InnerException ?? error).Message);
                }
            }

            foreach (Type type in TypesIn(assembly).Where(t => !t.ContainsGenericParameters))
                foreach (FieldInfo field in type.GetFields(Declared | BindingFlags.Static).Where(CanHoldDef))
                    Read(field, null, type.FullName.Replace('+', '.'));
            foreach (Mod mod in LoadedModManager.ModHandles.Where(m => m.GetType().Assembly == assembly))
                waiting.Enqueue((mod, mod.GetType().FullName.Replace('+', '.')));

            while (waiting.Count > 0)
            {
                (object value, string path) = waiting.Dequeue();
                if (value == null || value is string) continue;
                Type type = value.GetType();
                if (value is Def def && IsStale(def))
                {
                    // One line for a collection, however many it holds.
                    string field = Regex.Replace(path, @"\[\d+\]", "[]");
                    found[field] = found.TryGetValue(field, out var known) ? (known.Message, known.More + 1)
                        : (path + " holds " + type.Name + " " + def.defName + ", which the game no longer uses", 0);
                    continue;
                }
                // A current mod-defined Def can still cache an old Def in one of its own fields.
                // Stop at the game's Def classes so we don't follow the entire database.
                if (value is Def && type.Assembly != assembly) continue;
                if (!type.IsValueType && !seen.Add(value)) continue;
                if (value is Delegate call)
                {
                    foreach (Delegate one in call.GetInvocationList())
                        waiting.Enqueue((one.Target, path + " (the delegate's target)"));
                }
                else if (type.IsArray || type.Namespace is string space && space.StartsWith("System.Collections", StringComparison.Ordinal) && value is IEnumerable)
                {
                    if (type.IsArray && !CanHoldDef(type.GetElementType())) continue;
                    int n = 0;
                    foreach (object item in (IEnumerable)value)
                        waiting.Enqueue((item, path + "[" + n++ + "]"));
                }
                else
                {
                    bool own = type.Assembly == assembly || value is ITuple || type.IsGenericType && type.GetGenericTypeDefinition() == typeof(KeyValuePair<,>);
                    for (Type part = type; part != null && part != typeof(object); part = part.BaseType)
                    {
                        if (value is Def && part.Assembly != assembly) break;
                        foreach (FieldInfo field in part.GetFields(Declared | BindingFlags.Instance))
                            if (own ? CanHoldDef(field) : typeof(Def).IsAssignableFrom(field.FieldType))
                                Read(field, value, path);
                    }
                }
            }
            problems.AddRange(found.Values.Select(f => f.Message + (f.More == 0 ? "" : ", and " + f.More + " more")));
            return problems;
        }

        private static IEnumerable<Type> TypesIn(Assembly assembly)
        {
            try
            {
                return assembly.GetTypes();
            }
            catch (ReflectionTypeLoadException error)
            {
                // A class for a mod that isn't loaded has nothing to hold.
                return error.Types.Where(t => t != null);
            }
        }

        private static bool CanHoldDef(FieldInfo field) => !field.IsLiteral && CanHoldDef(field.FieldType);

        private static bool CanHoldDef(Type type) => !type.IsPrimitive && !type.IsEnum && !type.IsPointer && type != typeof(string);

        // A def the database once held has an index. One that the mod made for itself and never added has none.
        private static bool IsStale(Def def)
        {
            Type database = def.GetType();
            for (Type type = database; type != typeof(Def); type = type.BaseType)
                if (!type.IsAbstract)
                    database = type;
            Def current = def.defName == null ? null : GenDefDatabase.GetDefSilentFail(database, def.defName, specialCaseForSoundDefs: false);
            return current != def && (current != null || def.index != ushort.MaxValue);
        }
    }
}
