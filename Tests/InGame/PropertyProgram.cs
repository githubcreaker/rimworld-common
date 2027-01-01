using System;
using System.Globalization;
using System.IO;
using System.Runtime.Loader;

namespace RimWorldTests;

internal static class PropertyProgram
{
    private static int Main(string[] args)
    {
        CultureInfo.CurrentCulture = CultureInfo.InvariantCulture;
        AssemblyLoadContext.Default.Resolving += (context, name) =>
        {
            string path = name.Name == "0Harmony" ? args[1] : Path.Combine(args[0], name.Name + ".dll");
            return File.Exists(path) ? context.LoadFromAssemblyPath(path) : null;
        };
        try
        {
            var suite = new PropertySuite();
            ModProperties.Register(suite);
            return suite.Run(uint.Parse(args[2]), int.Parse(args[3]), int.Parse(args[4]), args[5]);
        }
        catch (Exception error)
        {
            Console.Error.WriteLine("FAILED: " + error);
            return 2;
        }
    }
}
