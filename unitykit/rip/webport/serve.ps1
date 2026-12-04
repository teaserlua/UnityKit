# RipKit: hosts this folder at http://localhost:PORT with nothing installed (PowerShell only).
# Close the window to stop. The build's .unityweb files unpack themselves (decompression fallback).
param([int]$port = __PORT__)
$root = $PSScriptRoot
$types = @{ '.html'='text/html; charset=utf-8'; '.js'='application/javascript'; '.css'='text/css'; '.json'='application/json';
  '.png'='image/png'; '.jpg'='image/jpeg'; '.ico'='image/x-icon'; '.wasm'='application/wasm'; '.txt'='text/plain';
  '.mp4'='video/mp4'; '.webm'='video/webm'; '.bank'='application/octet-stream' }
$l = New-Object System.Net.HttpListener
$l.Prefixes.Add("http://localhost:$port/")
$l.Start()
Write-Host "Running at http://localhost:$port  (close this window to stop)"
Start-Process "http://localhost:$port/"
while ($l.IsListening) {
  $c = $l.GetContext(); $res = $c.Response
  try {
    $rel = [Uri]::UnescapeDataString($c.Request.Url.AbsolutePath.TrimStart('/'))
    if ($rel -eq '') { $rel = 'index.html' }
    $path = [IO.Path]::GetFullPath((Join-Path $root $rel))
    if (-not $path.StartsWith($root) -or -not (Test-Path $path -PathType Leaf)) { $res.StatusCode = 404 }
    else {
      $ext = [IO.Path]::GetExtension($path).ToLower()
      $res.ContentType = if ($types[$ext]) { $types[$ext] } else { 'application/octet-stream' }
      $res.Headers.Add('Cache-Control','no-cache')
      $fs = [IO.File]::OpenRead($path); $res.ContentLength64 = $fs.Length
      try { $fs.CopyTo($res.OutputStream) } finally { $fs.Close() }
    }
  } catch { } finally { try { $res.Close() } catch { } }
}
