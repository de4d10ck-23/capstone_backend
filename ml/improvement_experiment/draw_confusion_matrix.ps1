Add-Type -AssemblyName System.Drawing
$report = Get-Content (Join-Path $PSScriptRoot 'report.json') -Raw | ConvertFrom-Json
$m = $report.protocols.historical_split.candidate
$bitmap = New-Object System.Drawing.Bitmap 1800,1320
$g = [System.Drawing.Graphics]::FromImage($bitmap)
$g.Clear([System.Drawing.Color]::White)
$g.SmoothingMode = 'AntiAlias'
$g.TextRenderingHint = 'AntiAliasGridFit'
$ink = [System.Drawing.ColorTranslator]::FromHtml('#203e52')
function Label($text, $size, $x, $y, $bold = $false, $color = $ink) {
    $style = if ($bold) { [System.Drawing.FontStyle]::Bold } else { [System.Drawing.FontStyle]::Regular }
    $font = New-Object System.Drawing.Font('Arial', $size, $style, [System.Drawing.GraphicsUnit]::Pixel)
    $brush = New-Object System.Drawing.SolidBrush($color)
    $g.DrawString([string]$text, $font, $brush, [single]$x, [single]$y)
    $font.Dispose(); $brush.Dispose()
}
function CenterLabel($text, $size, $cx, $y, $bold = $false, $color = $ink) {
    $style = if ($bold) { [System.Drawing.FontStyle]::Bold } else { [System.Drawing.FontStyle]::Regular }
    $font = New-Object System.Drawing.Font('Arial', $size, $style, [System.Drawing.GraphicsUnit]::Pixel)
    $width = $g.MeasureString([string]$text, $font).Width
    $font.Dispose()
    Label $text $size ($cx - $width / 2) $y $bold $color
}
Label 'Tuned Random Forest Model' 48 110 75 $true
Label 'Confusion matrix on the original test split' 32 110 140
Label '144 test records | Cell values show numbers of records' 25 110 200
CenterLabel 'PREDICTED CLASS' 27 1000 285 $true
CenterLabel 'Safe (0)' 30 780 345 $true
CenterLabel 'Contaminated (1)' 30 1230 345 $true
Label 'ACTUAL CLASS' 25 80 665 $true
CenterLabel 'Safe (0)' 29 350 500 $true
CenterLabel 'Contaminated (1)' 29 350 770 $true
$cells = @(
    @{x=555; y=410; value=$m.tn; label='True negative'; fill='#abd3df'; white=$false},
    @{x=1005; y=410; value=$m.fp; label='False positive'; fill='#edf5f8'; white=$false},
    @{x=555; y=680; value=$m.fn; label='False negative'; fill='#c8e1e9'; white=$false},
    @{x=1005; y=680; value=$m.tp; label='True positive'; fill='#226980'; white=$true}
)
foreach ($cell in $cells) {
    $brush = New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml($cell.fill))
    $g.FillRectangle($brush, $cell.x, $cell.y, 442, 262)
    $brush.Dispose()
    $color = if ($cell.white) { [System.Drawing.Color]::White } else { $ink }
    CenterLabel $cell.value 78 ($cell.x + 221) ($cell.y + 55) $true $color
    CenterLabel $cell.label 27 ($cell.x + 221) ($cell.y + 164) $false $color
}
Label 'Actual totals: 41 Safe and 103 Contaminated. Positive class: Contaminated (1).' 25 110 1000
Label 'Correct predictions: 118 / 144 (81.94%) | Incorrect predictions: 26 / 144 (18.06%)' 25 110 1045
Label 'Contaminated precision: 86.67% | Contaminated recall: 88.35%' 25 110 1090
Label 'Exploratory evaluation: scenario-generated weather and labels.' 24 110 1165
Label 'Previously inspected test split; these results do not validate real-world forecasting.' 24 110 1205
$output = Join-Path $PSScriptRoot 'tuned_confusion_matrix.png'
$bitmap.Save($output, [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose(); $bitmap.Dispose()
Write-Output $output
