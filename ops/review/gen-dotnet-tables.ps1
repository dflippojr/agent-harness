# Writes ops/review/review_runner/_dotnet_tables.py: the .NET facts the Python port of the publication scan
# (#993, stage 2) needs and Python cannot compute itself, read from the running .NET by asking it.
#   pwsh -NoProfile -File ops/review/gen-dotnet-tables.ps1
# Run it in the invariant culture (LANG=C.UTF-8), as review.yml's Linux runners are, and commit the result.
[cultureinfo]::CurrentCulture = [cultureinfo]::InvariantCulture
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Globalization;
using System.Text;
using System.Text.RegularExpressions;
public static class ReviewTables {
    static string Ranges(Func<char, bool> test) {
        var sb = new StringBuilder();
        int start = -1;
        for (int i = 0; i <= 0x10000; i++) {
            bool hit = i < 0x10000 && test((char)i);
            if (hit && start < 0) start = i;
            if (!hit && start >= 0) {
                if (sb.Length > 0) sb.Append(' ');
                if (start == i - 1) sb.AppendFormat("{0:X4}", start); else sb.AppendFormat("{0:X4}-{1:X4}", start, i - 1);
                start = -1;
            }
        }
        return "_ranges(\"" + sb.ToString() + "\")";
    }
    // A dict from each needle to its ranges, each distinct value written once as a constant ahead of the dict.
    static void Blockers(StringBuilder sb, string name, string comment, Func<char, Func<char, bool>> test) {
        var constants = new Dictionary<string, string>();
        var entries = new StringBuilder();
        foreach (char needle in "<>)\n%\"';^") {
            string key = needle == '\n' ? "\\n" : needle == '"' ? "\\\"" : needle.ToString();
            string ranges = Ranges(test(needle));
            if (!constants.ContainsKey(ranges)) {
                constants[ranges] = string.Format("_{0}_{1}", name, constants.Count);
                sb.AppendFormat("{0} = {1}\n", constants[ranges], ranges);
            }
            entries.AppendFormat("    \"{0}\": {1},\n", key, constants[ranges]);
        }
        sb.AppendFormat("{0}\n{1} = {{\n{2}}}\n", comment, name, entries);
    }
    static Func<char, bool> Re(string pattern) {
        var re = new Regex(pattern);
        return c => re.IsMatch(c.ToString());
    }
    public static string Build() {
        var sb = new StringBuilder();
        var classes = new Dictionary<string, string> {
            { "WORD", @"\A\w\z" }, { "DIGIT", @"\A\d\z" }, { "SPACE", @"\A\s\z" }, { "BOUNDARY_WORD", @"\A\b" },
            { "LETTER", @"\A\p{L}\z" }, { "NUMBER", @"\A\p{N}\z" }, { "MARK", @"\A\p{M}\z" }, { "FORMAT", @"\A\p{Cf}\z" },
        };
        foreach (var entry in classes) {
            sb.AppendFormat("{0} = {1}\n", entry.Key, Ranges(Re(entry.Value)));
        }
        sb.Append("# Characters an IgnoreCase pattern matches for each ASCII letter, beyond its two ASCII cases.\nCASE_EXTRAS = {\n");
        for (char letter = 'a'; letter <= 'z'; letter++) {
            var one = new Regex(@"\A" + letter + @"\z", RegexOptions.IgnoreCase);
            var cls = new Regex(@"\A[" + letter + @"]\z", RegexOptions.IgnoreCase);
            var extra = new StringBuilder();
            for (int i = 128; i < 0x10000; i++) {
                string s = ((char)i).ToString();
                bool a = one.IsMatch(s), b = cls.IsMatch(s);
                if (a != b) throw new Exception("class and literal differ");
                if (a) extra.AppendFormat("\\u{0:x4}", i);
            }
            if (extra.Length > 0) sb.AppendFormat("    \"{0}\": \"{1}\",\n", letter, extra);
        }
        sb.Append("}\n");
        var compare = CultureInfo.InvariantCulture.CompareInfo;
        sb.AppendFormat("# Characters culture-aware StartsWith skips before \"<\" (and EndsWith after it).\nSTARTS_IGNORED = {0}\n",
            Ranges(c => c != '<' && (c + "<").StartsWith("<", StringComparison.InvariantCulture)));
        sb.AppendFormat("ENDS_IGNORED = {0}\n",
            Ranges(c => c != '<' && ("<" + c).EndsWith("<", StringComparison.InvariantCulture)));
        Blockers(sb, "FOLLOW_BLOCKERS", "# For each character a culture-aware IndexOf, StartsWith or EndsWith looks for: the characters that, right after\n# it, keep it from matching there (a combining mark joins it).",
            needle => c => (needle.ToString() + c).IndexOf(needle.ToString(), StringComparison.InvariantCulture) != 0);
        Blockers(sb, "STARTS_BLOCKERS", "# The same for StartsWith.",
            needle => c => !(needle.ToString() + c).StartsWith(needle.ToString(), StringComparison.InvariantCulture));
        sb.AppendFormat("# Characters PowerShell's -eq ignores inside a word (ICU collation).\nEQUALS_IGNORED = {0}\n",
            Ranges(c => string.Compare("ru" + c + "by", "ruby", CultureInfo.InvariantCulture, CompareOptions.IgnoreCase) == 0));
        return sb.ToString();
    }
}
'@
$entities = foreach ($line in [IO.File]::ReadAllLines((Join-Path $PSScriptRoot 'html5-entities.tsv'))) {
    $name = $line.Split("`t")[0]
    if (-not $name.EndsWith(';')) { continue }
    $reference = "&$name"
    $decoded = [System.Net.WebUtility]::HtmlDecode($reference)
    if ($decoded -cne $reference) {
        $codes = @($decoded.ToCharArray() | ForEach-Object { '\u{0:x4}' -f [int]$_ }) -join ''
        "    `"$($name.TrimEnd(';'))`": `"$codes`","
    }
}
$out = @(
    '"""Generated by ops/review/gen-dotnet-tables.ps1 from .NET ' + [Environment]::Version + '; do not edit.'
    ''
    'Inclusive UTF-16 code unit ranges of the .NET regex classes the publication scan uses, the case equivalents of'
    'IgnoreCase matching, the characters invariant-culture comparison ignores, and WebUtility.HtmlDecode''s names.'
    '"""'
    ''
    '# ruff: noqa: E501'
    ''
    ''
    'def _ranges(spec: str) -> tuple[tuple[int, int], ...]:'
    '    # Inclusive ranges written as hex code units, XXXX or XXXX-YYYY, separated by spaces.'
    '    return tuple((int(low, 16), int(high or low, 16)) for low, _, high in (item.partition("-") for item in spec.split()))'
    ''
    ''
    [ReviewTables]::Build()
    '# The names WebUtility.HtmlDecode decodes (with their semicolon) and the UTF-16 text each decodes to.'
    'HTML_DECODE_NAMES = {'
    $entities
    '}'
)
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'review_runner/_dotnet_tables.py'), (($out -join "`n") + "`n"))
