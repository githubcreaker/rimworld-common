using System.Collections.Generic;

namespace ValeFixtures
{
    public static class Strings
    {
        public static string All()
        {
            var d = new Dictionary<string, string> { ["k"] = "v" };
            int n = 2;
            string a = @"first line
// zzone inside a verbatim string
last line"; // qqone after the verbatim string
            string b = """
                // zztwo inside a raw string
                """; // qqtwo after the raw string
            string c = $@"x {a} ""quoted"" // zzthree
                "; /* qqthree in a block */ int m = 1; // qqfour, the second comment on the line
            string e = "\"// zzfour"; char f = '"'; char g = '\''; // qqfive after char literals
            string h = $$"""{{a}} // zzfive""";
            string i = @$"
// zzsix"; // qqsix after an interpolated verbatim string
            string j = $"{d["k"]} and {(n > 1 ? "// zzseven" : "b")}"; // qqseven after strings inside a hole
            string k = $@"{d["k"]}
// zzeight
{"// zznine"}"; // qqeight
            string l = $"{{zzten}} {n:D2} {new { X = "// zzeleven" }.X}"; // qqnine
            string o = $$"""{{d["k"]}} {"// zztwelve"} {{"// zzthirteen"}}"""; // qqten
            string q = $"{$"{"// zzfourteen"}"}"; // qqeleven after nested interpolation
            char r = '{'; // qqtwelve
            string s = $"{
                "// zzfifteen"
            }"; // qqthirteen after a line break in a hole
            string t = $"{n,4:D2}{'"'}{"// zzsixteen"}"; // qqfourteen
            string u = $"{n /* zzseventeen */}"; // qqfifteen
            string v = "‘zzeighteen’ “in a string”"; // qqsixteen after curly quotes in a string
            return a + b + c + m + e + f + g + h + i + j + k + l + o + q + r + s + t + u + v;
        }
    }
}
