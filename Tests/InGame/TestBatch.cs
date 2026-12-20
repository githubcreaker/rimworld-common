using System;
using Verse;

namespace RimWorldTests
{
    // The game destroys GameComponents on return to the menu. Keep only the phase
    // and the result here, never a reference to the old game or any of its pawns.
    internal static class TestBatch
    {
        private static string second;
        private static bool passed;

        internal static bool Scenario(string flag, out string name)
        {
            name = second;
            return name != null || GenCommandLine.TryGetCommandLineArg(flag, out name);
        }

        internal static string RunId(string flag)
        {
            GenCommandLine.TryGetCommandLineArg(flag + "run", out string id);
            return second == null ? id : id + ".2";
        }

        internal static string ResultId(string flag, bool pass)
        {
            passed = pass;
            return GenCommandLine.TryGetCommandLineArg(flag + "next", out _) ? " run=" + RunId(flag) : "";
        }

        // Called at the point the harness normally quits, after the result and any final frames.
        internal static void ExitOrContinue(string flag, string first, string next, Action atMenu)
        {
            if (!GenCommandLine.TryGetCommandLineArg(flag + "next", out string requested))
            {
                Root.Shutdown();
                return;
            }
            string prefix = "[" + flag.ToUpperInvariant() + "] ";
            if (second != null || !passed || requested != next || !Scenario(flag, out string current) || current != first)
            {
                Log.Message(prefix + "BATCH END run=" + RunId(flag));
                Root.Shutdown();
                return;
            }

            second = next;
            passed = false;
            Log.Message(prefix + "NEXT scenario=" + next + " run=" + RunId(flag));
            // Leave the component update before disposing the game. Going to the
            // menu clears queued events, so queue the callback only afterwards.
            LongEventHandler.QueueLongEvent(() =>
            {
                GenScene.GoToMainMenu();
                LongEventHandler.QueueLongEvent(() =>
                {
                    if (!GenScene.InEntryScene || Current.Game != null)
                        throw new InvalidOperationException("Expected an empty main menu before " + next);
                    atMenu();
                }, "LoadingLongEvent", false, Abort);
            }, "LoadingLongEvent", false, Abort);
        }

        private static void Abort(Exception error)
        {
            Log.Error("Failed to change test scenarios: " + error);
            Root.Shutdown();
        }
    }
}
