using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using RimWorld;
using Verse;

namespace RimWorldTests
{
    internal static class TestWorldIdeos
    {
        // World generation can give a faction an ideoligion already queued for removal.
        // The first tick drains the queue without checking ownership again. Call this
        // only from an active harness's StartedNewGame, never when loading a save.
        internal static void CheckRemovalQueue(string prefix)
        {
            FieldInfo field = typeof(IdeoManager).GetField("toRemove", BindingFlags.NonPublic | BindingFlags.Instance);
            if (Find.IdeoManager == null || !(field?.GetValue(Find.IdeoManager) is List<Ideo> queued))
            {
                Log.Warning(prefix + "can't read the game's queue of ideoligions to remove (IdeoManager.toRemove)");
                return;
            }

            for (int i = queued.Count - 1; i >= 0; i--)
            {
                Ideo ideo = queued[i];
                if (ideo == null) continue;
                Faction holder = Find.FactionManager.AllFactions.FirstOrDefault(f => f.ideos != null && f.ideos.Has(ideo));
                if (holder == null) continue;
                queued.RemoveAt(i);
                Log.Message(prefix + "took " + ideo.name + " out of the game's queue of ideoligions to remove, as "
                    + holder.Name + " holds it (a vanilla world-generation slip that would log errors)");
            }
        }
    }
}
