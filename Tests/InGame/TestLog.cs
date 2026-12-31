using System;
using System.Linq;
using Verse;

namespace RimWorldTests
{
    // The runner reads these records even when the scenario loads a save without the mod.
    internal static class TestLog
    {
        internal static void Start(string prefix, string scenario, string run, string dllField, string assemblyName,
            bool includeMods = true, string expansions = null)
        {
            string line = prefix + "start scenario=" + scenario + " run=" + run;
            if (expansions != null) line += " expansions=" + expansions;
            if (includeMods)
                line += " mods=" + string.Join(",", ModsConfig.ActiveModsInLoadOrder.Select(m => m.PackageId.ToLowerInvariant()));

            // Keep every match so a duplicate can't pass as the intended DLL. Paths can contain spaces and come last.
            string[] paths = AppDomain.CurrentDomain.GetAssemblies().Where(a => a.GetName().Name == assemblyName)
                .Select(a => a.Location).ToArray();
            Log.Message(line + " " + dllField + "=" + (paths.Length == 0 ? "none" : string.Join("|", paths)));
        }

        // Some early failures are errors in the game log. The caller chooses the severity.
        internal static string Result(string prefix, string scenario, bool pass, string fields = "", string reason = null)
        {
            return prefix + "RESULT " + (pass ? "PASS" : "FAIL") + (scenario == null ? "" : " scenario=" + scenario)
                + fields + (reason == null ? "" : " : " + reason);
        }

        internal static void SkipScenario(string prefix, string scenario, string reason) =>
            Log.Message(prefix + "RESULT SKIP scenario=" + scenario + " : " + reason);

        internal static void Test(string prefix, string name, bool pass, string detail) =>
            Log.Message(prefix + "TEST " + name + (pass ? " PASS: " : " FAIL: ") + detail);
    }
}
