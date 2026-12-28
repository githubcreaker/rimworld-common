// Checks a mod's Harmony patches and reflection lookups against the game's signatures. patches.py builds and runs this.
// It only reads the DLLs: nothing in them runs, so RimRef's signatures are enough.

using System;
using System.Collections.Generic;
using System.Collections.Immutable;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Reflection.Emit;
using System.Reflection.Metadata;
using System.Reflection.Metadata.Ecma335;
using System.Reflection.PortableExecutable;

internal static class Program
{
    private static int Main(string[] args)
    {
        // The game's folder, Harmony's DLL, then the mod's DLLs.
        Dictionary<string, string> paths = new(StringComparer.OrdinalIgnoreCase);
        // The runtime's own copies come first: the game's folder can hold a few of the same assemblies.
        IEnumerable<string> dlls = Directory.GetFiles(Path.GetDirectoryName(typeof(object).Assembly.Location), "*.dll")
            .Concat(args.Skip(1)).Concat(Directory.GetFiles(args[0], "*.dll"));
        foreach (string dll in dlls)
        {
            paths.TryAdd(Path.GetFileNameWithoutExtension(dll), dll);
        }
        using MetadataLoadContext context = new(new Resolver(paths), "System.Private.CoreLib");
        int problems = 0;
        foreach (string dll in args.Skip(2))
        {
            Checker checker = new(context, dll);
            checker.Run();
            foreach (string problem in checker.Problems)
            {
                Console.WriteLine("::error::" + problem);
            }
            foreach (string note in checker.Unchecked)
            {
                Console.WriteLine("Not checked: " + note);
            }
            Console.WriteLine($"{Path.GetFileName(dll)}: {checker.Patches} patch method target(s) and {checker.Lookups} lookup(s) checked, "
                + $"{checker.Unchecked.Count} not checked, {checker.Problems.Count} problem(s)");
            problems += checker.Problems.Count;
        }
        return problems == 0 ? 0 : 1;
    }

    private sealed class Resolver(Dictionary<string, string> paths) : MetadataAssemblyResolver
    {
        public override Assembly Resolve(MetadataLoadContext context, AssemblyName name) =>
            paths.TryGetValue(name.Name, out string path) ? context.LoadFromAssemblyPath(path) : null;
    }
}

/// <summary>A member that code looks up by name, and what was found.</summary>
internal sealed record Lookup(string Where, string Text, MethodBase Method);

internal sealed class Checker
{
    private const BindingFlags All = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance | BindingFlags.Static;
    private const BindingFlags Declared = All | BindingFlags.DeclaredOnly;
    private static readonly string[] Kinds = { "Prefix", "Postfix", "Finalizer", "Transpiler", "ReversePatch" };

    private readonly Assembly mod;
    private readonly string path;
    private readonly Bodies bodies;
    private readonly Dictionary<MethodBase, List<Lookup>> found = new();
    private readonly HashSet<MethodBase> incomplete = new();

    public readonly SortedSet<string> Problems = new(StringComparer.Ordinal);
    public readonly SortedSet<string> Unchecked = new(StringComparer.Ordinal);
    public int Patches;
    public int Lookups;

    public Checker(MetadataLoadContext context, string dll)
    {
        path = dll;
        mod = context.LoadFromAssemblyPath(Path.GetFullPath(dll));
        bodies = new Bodies(context, mod, dll);
    }

    public void Run()
    {
        Type[] types = mod.GetTypes();
        foreach (Type type in types)
        {
            foreach (MethodBase method in type.GetMethods(Declared).Cast<MethodBase>().Concat(type.GetConstructors(Declared)))
            {
                Scan(method);
            }
        }
        foreach (Type type in types)
        {
            PatchClass(type);
        }
    }

    // ---- Lookups in code ----

    private void Scan(MethodBase method)
    {
        List<Lookup> lookups = found[method] = new List<Lookup>();
        List<(Type Type, string Name)> patchMethods = new();
        int patchCalls = 0;
        string where = Name(method.DeclaringType) + "." + method.Name;
        foreach (Call call in bodies.Calls(method))
        {
            if (call.Type == "HarmonyLib.Harmony" && call.Name == "Patch")
            {
                patchCalls++;
            }
            else if (call.Type == "HarmonyLib.HarmonyMethod" && call.Name == ".ctor")
            {
                if (call.First<Type>() is { } holder && call.First<string>() is { } name)
                {
                    patchMethods.Add((holder, name));
                }
            }
            else if (Finder.For(call) is { } finder)
            {
                Find(where, call, finder, method, lookups);
            }
        }
        if (patchCalls == 0)
        {
            return;
        }
        // Without following branches, only a method that patches one target shows which patch methods go with it.
        if (patchCalls == 1 && lookups.Count == 1 && lookups[0].Method != null && patchMethods.Count > 0 && !incomplete.Contains(method))
        {
            foreach ((Type holder, string name) in patchMethods)
            {
                MethodInfo[] matches = holder.GetMethods(Declared).Where(m => m.Name == name).ToArray();
                if (matches.Length == 1)
                {
                    PatchMethod(matches[0], lookups[0].Method, name);
                }
                else
                {
                    Problems.Add($"{where}: {Name(holder)} has {matches.Length} methods named {name}, expected one");
                }
            }
        }
        else
        {
            Unchecked.Add($"{where}: which patch methods its Harmony.Patch call uses");
        }
    }

    private void Find(string where, Call call, Finder finder, MethodBase method, List<Lookup> lookups)
    {
        Type type = call.First<Type>();
        string name = call.First<string>();
        string shown = (type == null ? "?" : Name(type)) + "." + (finder.Constructor ? "ctor" : name ?? "?");
        if (type == null || (name == null && !finder.Constructor))
        {
            incomplete.Add(method);
            Unchecked.Add($"{where}: {call.Name} of {shown}");
            return;
        }
        // A Type[] that is given but couldn't be read leaves only the name to check.
        int typesAt = call.Parameters.IndexOf("System.Type[]");
        object given = typesAt < 0 ? Bodies.Null : call.Arguments[typesAt];
        Type[] types = (given as List<object>)?.All(t => t is Type) == true ? ((List<object>)given).Cast<Type>().ToArray() : null;
        bool unread = types == null && given != Bodies.Null;
        int flagsAt = call.Parameters.IndexOf("System.Reflection.BindingFlags");
        BindingFlags flags = finder.Flags;
        if (flagsAt >= 0)
        {
            flags = call.Arguments[flagsAt] is int value ? (BindingFlags)value : All;
        }
        Lookups++;
        MemberInfo[] members = finder.Search(type, name, flags);
        if (types != null && !finder.IsField)
        {
            members = members.Where(m => Takes(m, types)).ToArray();
            shown += "(" + string.Join(", ", types.Select(Name)) + ")";
        }
        if (members.Length == 0)
        {
            Problems.Add($"{where}: {call.Name} finds no {shown}");
        }
        else if (members.Length > 1 && !unread)
        {
            Problems.Add($"{where}: {call.Name} finds {members.Length} of {shown}, so name its parameter types");
        }
        MethodBase target = members.Length != 1 ? null : members[0] switch
        {
            MethodBase found => found,
            PropertyInfo property => finder.Setter ? property.GetSetMethod(true) : property.GetGetMethod(true),
            _ => null,
        };
        if (members.Length == 1 && members[0] is PropertyInfo && target == null)
        {
            Problems.Add($"{where}: {shown} has no {(finder.Setter ? "setter" : "getter")}");
        }
        lookups.Add(new Lookup(where, shown, target));
    }

    private static bool Takes(MemberInfo member, Type[] types)
    {
        ParameterInfo[] parameters = member is PropertyInfo property ? property.GetIndexParameters() : ((MethodBase)member).GetParameters();
        return parameters.Select(p => p.ParameterType).SequenceEqual(types);
    }

    // ---- Patch classes ----

    private void PatchClass(Type type)
    {
        Target shared = Target.Read(type.GetCustomAttributesData());
        foreach (MethodInfo method in type.GetMethods(Declared))
        {
            IList<CustomAttributeData> attributes = method.GetCustomAttributesData();
            Target own = Target.Read(attributes);
            if (shared == null && own == null)
            {
                continue;
            }
            string kind = Kinds.FirstOrDefault(k => method.Name == k || Has(attributes, "Harmony" + k));
            if (kind == null)
            {
                continue;
            }
            foreach (MethodBase target in Targets(type, Target.Merge(shared, own)))
            {
                PatchMethod(method, target, kind);
            }
        }
    }

    /// <summary>The methods a patch class patches. A target that isn't there is a problem, noted here.</summary>
    private IEnumerable<MethodBase> Targets(Type patch, Target target)
    {
        string where = Name(patch);
        MethodInfo chooser = patch.GetMethods(Declared).FirstOrDefault(m => m.Name is "TargetMethod" or "TargetMethods"
            || Has(m.GetCustomAttributesData(), "HarmonyTargetMethod") || Has(m.GetCustomAttributesData(), "HarmonyTargetMethods"));
        if (chooser != null)
        {
            // An iterator's code is in a class the compiler nests in this one.
            MethodBase[] code = patch.GetNestedTypes(BindingFlags.NonPublic).Where(t => t.Name.StartsWith("<" + chooser.Name + ">"))
                .SelectMany(t => t.GetMethods(Declared)).Append(chooser).ToArray<MethodBase>();
            List<Lookup> lookups = code.SelectMany(m => found.GetValueOrDefault(m) ?? new List<Lookup>()).ToList();
            if (lookups.Count == 0 || code.Any(incomplete.Contains))
            {
                Unchecked.Add($"{where}: targets chosen by {chooser.Name}");
            }
            return lookups.Where(l => l.Method != null).Select(l => l.Method);
        }
        if (target.Type == null)
        {
            Unchecked.Add($"{where}: patches {target.TypeName ?? "a type it doesn't name"}");
            return Array.Empty<MethodBase>();
        }
        string shown = Name(target.Type) + "." + (target.Method ?? target.Kind);
        IEnumerable<MethodBase> methods;
        switch (target.Kind)
        {
            case "Normal":
            case "Enumerator":
            case "Async":
                methods = target.Type.GetMethods(Declared).Where(m => m.Name == target.Method);
                break;
            case "Getter":
            case "Setter":
                methods = target.Type.GetProperties(Declared)
                    .Where(p => target.Method == null ? p.GetIndexParameters().Length > 0 : p.Name == target.Method)
                    .Select(p => target.Kind == "Getter" ? p.GetGetMethod(true) : p.GetSetMethod(true)).Where(m => m != null);
                break;
            case "Constructor":
                methods = target.Type.GetConstructors(Declared).Where(c => !c.IsStatic);
                break;
            case "StaticConstructor":
                methods = target.Type.GetConstructors(Declared).Where(c => c.IsStatic);
                break;
            default:
                Unchecked.Add($"{where}: {shown}, a {target.Kind} patch");
                return Array.Empty<MethodBase>();
        }
        if (target.Parameters != null)
        {
            shown += "(" + string.Join(", ", target.Parameters.Select(Name)) + ")";
            methods = methods.Where(m => m.GetParameters().Select(p => p.ParameterType).SequenceEqual(target.Parameters));
        }
        MethodBase[] matches = methods.ToArray();
        if (matches.Length != 1)
        {
            Problems.Add(matches.Length == 0
                ? $"{where}: patches {shown}, which {Name(target.Type)} doesn't declare"
                : $"{where}: patches {shown}, which has {matches.Length} overloads, so name its parameter types");
            return Array.Empty<MethodBase>();
        }
        if (matches[0].IsAbstract)
        {
            Problems.Add($"{where}: patches {shown}, which is abstract");
        }
        if (target.Kind is "Enumerator" or "Async")
        {
            Unchecked.Add($"{where}: parameters of a patch on {shown}'s {target.Kind.ToLowerInvariant()} code");
            return Array.Empty<MethodBase>();
        }
        return matches;
    }

    // ---- A patch method's parameters, which Harmony fills by name ----

    private void PatchMethod(MethodInfo patch, MethodBase target, string kind)
    {
        Patches++;
        if (kind is "Transpiler" or "ReversePatch")
        {
            return;
        }
        string where = $"{Name(patch.DeclaringType)}.{patch.Name}";
        string shown = $"{Name(target.DeclaringType)}.{target.Name}";
        Type returned = (target as MethodInfo)?.ReturnType;
        ParameterInfo[] originals = target.GetParameters();
        foreach (ParameterInfo parameter in patch.GetParameters())
        {
            string name = parameter.Name;
            Type type = Plain(parameter.ParameterType);
            if (Has(parameter.GetCustomAttributesData(), "HarmonyArgument") || Has(type.GetCustomAttributesData(), "HarmonyDelegate"))
            {
                Unchecked.Add($"{where}: parameter {name}");
                continue;
            }
            // A postfix that returns a value takes the result as its first parameter, under any name.
            if (parameter.Position == 0 && patch.ReturnType == parameter.ParameterType && patch.ReturnType.FullName != "System.Boolean"
                && originals.All(o => o.Name != name) && !name.StartsWith("__"))
            {
                Fits(where, name, type, returned, "result of " + shown);
            }
            else if (name.StartsWith("___"))
            {
                Type holder = target.DeclaringType;
                string field = name[3..];
                FieldInfo match = null;
                if (field.All(char.IsDigit))
                {
                    match = holder.GetFields(Declared).ElementAtOrDefault(int.Parse(field));
                }
                for (; match == null && holder != null; holder = holder.BaseType)
                {
                    match = holder.GetFields(Declared).FirstOrDefault(f => f.Name == field);
                }
                Fits(where, name, type, match?.FieldType, $"field {Name(target.DeclaringType)}.{field}");
            }
            else if (name == "__instance")
            {
                Fits(where, name, type, target.IsStatic ? null : target.DeclaringType, "instance of " + shown);
            }
            else if (name == "__result")
            {
                Fits(where, name, type, returned, "result of " + shown);
            }
            else if (name is "__state" or "__args" or "__originalMethod" or "__runOriginal" or "__exception")
            {
                continue;
            }
            else if (name.StartsWith("__") && int.TryParse(name[2..], out int index))
            {
                Fits(where, name, type, originals.ElementAtOrDefault(index)?.ParameterType, $"parameter {index} of {shown}");
            }
            else if (name.StartsWith("__") && originals.All(o => o.Name != name))
            {
                Unchecked.Add($"{where}: parameter {name}");
            }
            else
            {
                Fits(where, name, type, originals.FirstOrDefault(o => o.Name == name)?.ParameterType, $"parameter {name} of {shown}");
            }
        }
    }

    private void Fits(string where, string name, Type taken, Type given, string source)
    {
        given = given == null || given.FullName == "System.Void" ? null : Plain(given);
        if (given == null)
        {
            Problems.Add($"{where}: there is no {source} for its {name}");
        }
        else if (!taken.ContainsGenericParameters && !given.ContainsGenericParameters && !taken.IsAssignableFrom(given))
        {
            Problems.Add($"{where}: {name} is a {Name(taken)}, but the {source} is a {Name(given)}");
        }
    }

    private static Type Plain(Type type) => type.IsByRef ? type.GetElementType() : type;

    private static bool Has(IEnumerable<CustomAttributeData> attributes, string name) =>
        attributes.Any(a => a.AttributeType.FullName == "HarmonyLib." + name);

    private static string Name(Type type) => type.IsGenericType ? type.ToString() : type.FullName ?? type.Name;
}

/// <summary>What one or more [HarmonyPatch] attributes name.</summary>
internal sealed class Target
{
    public Type Type;
    public string TypeName;
    public string Method;
    public string Kind;
    public Type[] Parameters;

    public static Target Read(IEnumerable<CustomAttributeData> attributes)
    {
        Target target = null;
        foreach (CustomAttributeData attribute in attributes.Where(a => a.AttributeType.FullName == "HarmonyLib.HarmonyPatch"))
        {
            target ??= new Target();
            ParameterInfo[] parameters = attribute.Constructor.GetParameters();
            ImmutableArray<int> variations = default;
            for (int i = 0; i < parameters.Length; i++)
            {
                object value = attribute.ConstructorArguments[i].Value;
                switch (parameters[i].ParameterType.FullName)
                {
                    case "System.Type":
                        target.Type = (Type)value;
                        break;
                    case "System.String" when parameters[i].Name.Contains("ype", StringComparison.Ordinal):
                        target.TypeName = (string)value;
                        break;
                    case "System.String":
                        target.Method = (string)value;
                        break;
                    case "HarmonyLib.MethodType":
                        target.Kind = parameters[i].ParameterType.GetFields().First(f => f.IsLiteral && Equals(f.GetRawConstantValue(), value)).Name;
                        break;
                    case "System.Type[]" when value != null:
                        target.Parameters = Items(value).Select(v => (Type)v).ToArray();
                        break;
                    case "HarmonyLib.ArgumentType[]" when value != null:
                        variations = Items(value).Select(Convert.ToInt32).ToImmutableArray();
                        break;
                }
            }
            for (int i = 0; !variations.IsDefault && target.Parameters != null && i < variations.Length; i++)
            {
                // Normal, Ref, Out, Pointer.
                Type type = target.Parameters[i];
                target.Parameters[i] = variations[i] switch { 1 or 2 => type.MakeByRefType(), 3 => type.MakePointerType(), _ => type };
            }
        }
        return target;
    }

    public static Target Merge(Target shared, Target own) => new()
    {
        Type = own?.Type ?? shared?.Type,
        TypeName = own?.TypeName ?? shared?.TypeName,
        Method = own?.Method ?? shared?.Method,
        Kind = own?.Kind ?? shared?.Kind ?? "Normal",
        Parameters = own?.Parameters ?? shared?.Parameters,
    };

    private static IEnumerable<object> Items(object value) => ((IEnumerable<CustomAttributeTypedArgument>)value).Select(a => a.Value);
}

/// <summary>How one lookup method searches.</summary>
internal sealed record Finder(string Member, bool Walk, BindingFlags Flags, bool Setter = false)
{
    private const BindingFlags All = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance | BindingFlags.Static;

    public bool Constructor => Member == "Constructor";
    public bool IsField => Member == "Field";

    public static Finder For(Call call)
    {
        if (call.Type == "System.Type")
        {
            return call.Name is "GetMethod" or "GetField" or "GetProperty" or "GetConstructor"
                ? new Finder(call.Name[3..], false, BindingFlags.Public | BindingFlags.Instance
                    | (call.Name == "GetConstructor" ? 0 : BindingFlags.Static)) : null;
        }
        if (call.Type != "HarmonyLib.AccessTools")
        {
            return null;
        }
        bool declared = call.Name.StartsWith("Declared");
        string name = declared ? call.Name[8..] : call.Name;
        return name switch
        {
            "Method" or "Field" or "Property" or "Constructor" => new Finder(name, !declared, All),
            "PropertyGetter" => new Finder("Property", !declared, All),
            "PropertySetter" => new Finder("Property", !declared, All, true),
            _ => null,
        };
    }

    public MemberInfo[] Search(Type type, string name, BindingFlags flags)
    {
        if (!Walk && (flags & BindingFlags.DeclaredOnly) == 0 && Flags != All)
        {
            // Type's own search: inherited members too, and the most derived of those with the same parameters.
            return In(type, name, flags).GroupBy(Shape).Select(g => g.OrderByDescending(m => Depth(m.DeclaringType)).First()).ToArray();
        }
        for (Type holder = type; holder != null; holder = Walk ? holder.BaseType : null)
        {
            MemberInfo[] members = In(holder, name, flags | BindingFlags.DeclaredOnly);
            if (members.Length > 0)
            {
                return members;
            }
        }
        return Array.Empty<MemberInfo>();
    }

    private MemberInfo[] In(Type type, string name, BindingFlags flags) => Member switch
    {
        "Method" => type.GetMethods(flags).Where(m => m.Name == name).ToArray<MemberInfo>(),
        "Field" => type.GetFields(flags).Where(f => f.Name == name).ToArray<MemberInfo>(),
        "Property" => type.GetProperties(flags).Where(p => p.Name == name).ToArray<MemberInfo>(),
        _ => type.GetConstructors(flags).Where(c => !c.IsStatic).ToArray<MemberInfo>(),
    };

    private static string Shape(MemberInfo member) =>
        member is MethodBase method ? string.Join(",", method.GetParameters().Select(p => p.ParameterType.ToString())) : "";

    private static int Depth(Type type)
    {
        int depth = 0;
        for (; type != null; type = type.BaseType)
        {
            depth++;
        }
        return depth;
    }
}

/// <summary>A call in the mod's code. An argument that couldn't be read is null.</summary>
internal sealed record Call(string Type, string Name, List<string> Parameters, List<object> Arguments)
{
    public T First<T>() where T : class => Arguments.OfType<T>().FirstOrDefault();
}

/// <summary>
/// Reads method bodies far enough to know the constants passed to a call: types, strings, numbers and arrays of types.
/// Any other instruction makes what is on the stack unknown.
/// </summary>
internal sealed class Bodies
{
    /// <summary>A literal null, as opposed to an unknown value.</summary>
    public static readonly object Null = new();

    private static readonly Dictionary<short, OpCode> Codes = typeof(OpCodes).GetFields(BindingFlags.Public | BindingFlags.Static)
        .Select(f => (OpCode)f.GetValue(null)).ToDictionary(c => c.Value);

    private readonly PEReader pe;
    private readonly MetadataReader reader;
    private readonly Types types;

    public Bodies(MetadataLoadContext context, Assembly mod, string dll)
    {
        pe = new PEReader(File.OpenRead(dll));
        reader = pe.GetMetadataReader();
        types = new Types(context, mod);
    }

    public IEnumerable<Call> Calls(MethodBase method)
    {
        MethodDefinition definition = reader.GetMethodDefinition((MethodDefinitionHandle)MetadataTokens.EntityHandle(method.MetadataToken));
        if (definition.RelativeVirtualAddress == 0)
        {
            yield break;
        }
        byte[] il = pe.GetMethodBody(definition.RelativeVirtualAddress).GetILBytes();
        Stack<object> stack = new();
        object Pop() => stack.Count > 0 ? stack.Pop() : null;
        for (int at = 0; at < il.Length;)
        {
            short value = il[at++];
            if (value == 0xFE)
            {
                value = (short)(0xFE00 | il[at++]);
            }
            OpCode code = Codes[value];
            int operand = at;
            at += code.OperandType switch
            {
                OperandType.InlineNone => 0,
                OperandType.ShortInlineBrTarget or OperandType.ShortInlineI or OperandType.ShortInlineVar => 1,
                OperandType.InlineVar => 2,
                OperandType.InlineI8 or OperandType.InlineR => 8,
                OperandType.InlineSwitch => 4 + 4 * BitConverter.ToInt32(il, operand),
                _ => 4,
            };
            int token = code.OperandType is OperandType.InlineNone or OperandType.InlineSwitch || at - operand != 4 ? 0 : BitConverter.ToInt32(il, operand);
            if (code == OpCodes.Nop)
            {
                continue;
            }
            if (code == OpCodes.Ldtoken)
            {
                EntityHandle handle = MetadataTokens.EntityHandle(token);
                stack.Push(handle.Kind is HandleKind.TypeDefinition or HandleKind.TypeReference or HandleKind.TypeSpecification
                    ? types.Get(reader, handle) : null);
            }
            else if (code == OpCodes.Ldstr)
            {
                stack.Push(reader.GetUserString(MetadataTokens.UserStringHandle(token & 0xFFFFFF)));
            }
            else if (code == OpCodes.Ldnull)
            {
                stack.Push(Null);
            }
            else if (code == OpCodes.Ldc_I4)
            {
                stack.Push(token);
            }
            else if (code == OpCodes.Ldc_I4_S)
            {
                stack.Push((int)(sbyte)il[operand]);
            }
            else if (code.Value >= OpCodes.Ldc_I4_M1.Value && code.Value <= OpCodes.Ldc_I4_8.Value)
            {
                stack.Push(code.Value - OpCodes.Ldc_I4_0.Value);
            }
            else if (code == OpCodes.Dup)
            {
                object top = Pop();
                stack.Push(top);
                stack.Push(top);
            }
            else if (code == OpCodes.Newarr)
            {
                object length = Pop();
                stack.Push(types.Get(reader, MetadataTokens.EntityHandle(token))?.FullName == "System.Type" && length is int count
                    ? new List<object>(new object[count]) : null);
            }
            else if (code == OpCodes.Stelem_Ref)
            {
                object item = Pop();
                object index = Pop();
                if (Pop() is List<object> array && index is int i)
                {
                    array[i] = item;
                }
            }
            else if (code == OpCodes.Ldsfld && Member(token) is ("System.Type", "EmptyTypes", _, _))
            {
                stack.Push(new List<object>());
            }
            else if ((code == OpCodes.Call || code == OpCodes.Callvirt || code == OpCodes.Newobj)
                && Member(token) is (not null, not null, not null, _) member)
            {
                List<object> arguments = new();
                for (int i = 0; i < member.Parameters.Count; i++)
                {
                    arguments.Insert(0, Pop());
                }
                if (member.Instance && code != OpCodes.Newobj)
                {
                    arguments.Insert(0, Pop());
                    member.Parameters.Insert(0, member.Type);
                }
                if (member.Type == "System.Type" && member.Name == "GetTypeFromHandle")
                {
                    stack.Push(arguments[0]);
                }
                else if (member.Type == "System.Type" && member.Name == "MakeByRefType")
                {
                    stack.Push((arguments[0] as Type)?.MakeByRefType());
                }
                else
                {
                    yield return new Call(member.Type, member.Name, member.Parameters, arguments);
                    stack.Clear();
                }
            }
            else
            {
                stack.Clear();
            }
        }
    }

    /// <summary>A member of another assembly. Parameters is null for a field, and Type for one that isn't in a named type.</summary>
    private (string Type, string Name, List<string> Parameters, bool Instance) Member(int token)
    {
        EntityHandle handle = MetadataTokens.EntityHandle(token);
        if (handle.Kind != HandleKind.MemberReference)
        {
            return default;
        }
        MemberReference member = reader.GetMemberReference((MemberReferenceHandle)handle);
        if (member.Parent.Kind != HandleKind.TypeReference)
        {
            return default;
        }
        TypeReference parent = reader.GetTypeReference((TypeReferenceHandle)member.Parent);
        string type = reader.GetString(parent.Namespace) + "." + reader.GetString(parent.Name);
        string name = reader.GetString(member.Name);
        if (member.GetKind() == MemberReferenceKind.Field)
        {
            return (type, name, null, false);
        }
        MethodSignature<Type> signature = member.DecodeMethodSignature(types, null);
        return (type, name, signature.ParameterTypes.Select(t => t?.ToString()).ToList(), signature.Header.IsInstance);
    }
}

/// <summary>Turns the types that code names into loaded ones, or null for a type of an assembly that isn't here.</summary>
internal sealed class Types(MetadataLoadContext context, Assembly mod) : ISignatureTypeProvider<Type, object>
{
    public Type Get(MetadataReader reader, EntityHandle handle) => handle.Kind switch
    {
        HandleKind.TypeDefinition => GetTypeFromDefinition(reader, (TypeDefinitionHandle)handle, 0),
        HandleKind.TypeReference => GetTypeFromReference(reader, (TypeReferenceHandle)handle, 0),
        _ => reader.GetTypeSpecification((TypeSpecificationHandle)handle).DecodeSignature(this, null),
    };

    public Type GetTypeFromDefinition(MetadataReader reader, TypeDefinitionHandle handle, byte kind) =>
        mod.ManifestModule.GetTypes().First(t => t.MetadataToken == MetadataTokens.GetToken(handle));

    public Type GetTypeFromReference(MetadataReader reader, TypeReferenceHandle handle, byte kind)
    {
        TypeReference type = reader.GetTypeReference(handle);
        string name = reader.GetString(type.Name);
        if (type.ResolutionScope.Kind == HandleKind.TypeReference)
        {
            return GetTypeFromReference(reader, (TypeReferenceHandle)type.ResolutionScope, 0)
                ?.GetNestedType(name, BindingFlags.Public | BindingFlags.NonPublic);
        }
        if (type.ResolutionScope.Kind != HandleKind.AssemblyReference)
        {
            return null;
        }
        string space = reader.GetString(type.Namespace);
        try
        {
            AssemblyReference assembly = reader.GetAssemblyReference((AssemblyReferenceHandle)type.ResolutionScope);
            return context.LoadFromAssemblyName(reader.GetString(assembly.Name)).GetType(space.Length == 0 ? name : space + "." + name);
        }
        catch (FileNotFoundException)
        {
            return null;
        }
    }

    public Type GetTypeFromSpecification(MetadataReader reader, object generic, TypeSpecificationHandle handle, byte kind) => Get(reader, handle);
    public Type GetPrimitiveType(PrimitiveTypeCode code) => context.CoreAssembly.GetType("System." + code);
    public Type GetSZArrayType(Type element) => element?.MakeArrayType();
    public Type GetArrayType(Type element, ArrayShape shape) => element?.MakeArrayType(shape.Rank);
    public Type GetByReferenceType(Type element) => element?.MakeByRefType();
    public Type GetPointerType(Type element) => element?.MakePointerType();
    public Type GetPinnedType(Type element) => element;
    public Type GetModifiedType(Type modifier, Type unmodified, bool required) => unmodified;
    public Type GetGenericInstantiation(Type generic, ImmutableArray<Type> arguments) =>
        generic == null || arguments.Any(a => a == null) ? null : generic.MakeGenericType(arguments.ToArray());
    public Type GetFunctionPointerType(MethodSignature<Type> signature) => null;
    public Type GetGenericMethodParameter(object generic, int index) => null;
    public Type GetGenericTypeParameter(object generic, int index) => null;
}
