$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language,Windows.Globalization,ContentType=WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and $_.GetGenericArguments().Count -eq 1 } | Select-Object -First 1
function Wait-OcrAction ($operation, $returnType) {
 $future=$asTask.MakeGenericMethod($returnType).Invoke($null,@($operation))
 $future.GetAwaiter().GetResult()
}
$data=[Convert]::FromBase64String([Console]::ReadLine())
$stream=[Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
$writer=[System.IO.WindowsRuntimeStreamExtensions]::AsStreamForWrite($stream)
$writer.Write($data,0,$data.Length)
$writer.Flush()
$stream.Seek(0)
$dec=Wait-OcrAction ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bmp=Wait-OcrAction ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine=[Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('zh-Hans-CN'))
$res=Wait-OcrAction ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
foreach($line in $res.Lines){
 $w=($line.Words | Select-Object -First 1).BoundingRect
 [Console]::WriteLine(('{0} {1} {2}' -f $w.X, ($w.Y+$w.Height/2), ($line.Text -replace ' ','')))
}
