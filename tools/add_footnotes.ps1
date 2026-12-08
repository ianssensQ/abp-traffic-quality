# Заменяет метки [[key]] в docx на настоящие сноски Word.
# Использование: powershell -File add_footnotes.ps1 in.docx footnotes.json
param([string]$Docx, [string]$Json)
$fn = Get-Content -Raw -Encoding UTF8 $Json | ConvertFrom-Json
$w = New-Object -ComObject Word.Application
$w.Visible = $false
$d = $w.Documents.Open((Resolve-Path $Docx).Path)
$missing = @()
foreach ($p in $fn.PSObject.Properties) {
    $marker = "[[" + $p.Name + "]]"
    $r = $d.Content
    $f = $r.Find
    $f.ClearFormatting()
    $f.MatchWildcards = $false
    if ($f.Execute($marker)) {
        $r.Text = ""
        $n = $d.Footnotes.Add($r)
        $n.Range.Text = $p.Value
    } else { $missing += $p.Name }
}
$left = $d.Content.Text -match "\[\[[a-z0-9]+\]\]"
$d.Save()
$count = $d.Footnotes.Count
$d.Close()
$w.Quit()
"footnotes: $count; unused keys: $($missing -join ','); markers left: $left"
