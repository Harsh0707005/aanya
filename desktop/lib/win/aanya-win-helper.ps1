# aanya Windows desktop helper — the Windows "hands".
#
# One PERSISTENT PowerShell process speaking JSON lines: one request object per
# line on stdin ({id, op, args}), exactly one response line per request on
# stdout ({id, ok, ...} or {id, ok:false, error}). Started lazily by
# desktop/lib/win/helper-client.js and kept alive, so the UI Automation and
# Drawing assemblies load ONCE and every later action is a single round trip
# instead of a ~300ms process start.
#
# Everything here is built into Windows 10/11: System.Windows.Automation (UIA,
# the Windows twin of macOS Accessibility), System.Drawing (screen capture),
# user32 SendInput/mouse_event (input), Windows.Media.Ocr (on-device OCR).
# Nothing to install or bundle, so a downloaded app has full desktop control.
#
# Hybrid, accessibility-first: ui_tree/find/click_element/type_into act by
# element identity (exact, cheap). Coordinate ops (click_at/move/scroll/type)
# are the fallback the brain drives after a screenshot + vision. ocr gives
# precise text boxes for click_text without any vision model.
#
# Coordinates: SetProcessDPIAware() is called at start so screenshots, UIA
# rectangles and SendInput all agree in PHYSICAL pixels, origin = top-left of
# the virtual screen. Nothing is logged to stderr except a startup banner.

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::InputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms
try { Add-Type -AssemblyName UIAutomationClient } catch {}
try { Add-Type -AssemblyName UIAutomationTypes } catch {}

Add-Type -Namespace Aanya -Name Native -MemberDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public struct RECT { public int Left, Top, Right, Bottom; }
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
[DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
[DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
[DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
[DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
[DllImport("user32.dll")] public static extern void mouse_event(uint flags, int dx, int dy, int data, UIntPtr extra);
[DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra);
[DllImport("user32.dll")] public static extern short VkKeyScan(char ch);
'@

try { [Aanya.Native]::SetProcessDPIAware() | Out-Null } catch {}

$script:Version = '1'

# ---------------------------------------------------------------- utilities

function Out-Json($obj) {
  $json = $obj | ConvertTo-Json -Compress -Depth 12
  [Console]::Out.WriteLine($json)
  [Console]::Out.Flush()
}

function Fail($id, $msg) { Out-Json @{ id = $id; ok = $false; error = "$msg" } }

# NB: never name a parameter $args / $pid / $matches — those are PowerShell
# automatic variables ($PID is read-only; assigning it throws).
function Arg($o, $name, $default = $null) {
  if ($null -eq $o) { return $default }
  $p = $o.PSObject.Properties[$name]
  if ($null -eq $p -or $null -eq $p.Value) { return $default }
  return $p.Value
}

function Virtual-Screen {
  $vs = [System.Windows.Forms.SystemInformation]::VirtualScreen
  return @{ x = $vs.X; y = $vs.Y; w = $vs.Width; h = $vs.Height }
}

# Encode a Bitmap as PNG base64, downscaling so the long edge <= maxEdge (0 = none).
function Bitmap-ToPng($bmp, $maxEdge) {
  $downscaled = $false
  $out = $bmp
  $long = [Math]::Max($bmp.Width, $bmp.Height)
  if ($maxEdge -gt 0 -and $long -gt $maxEdge) {
    $scale = $maxEdge / $long
    $nw = [Math]::Max(1, [int][Math]::Round($bmp.Width * $scale))
    $nh = [Math]::Max(1, [int][Math]::Round($bmp.Height * $scale))
    $out = New-Object System.Drawing.Bitmap $nw, $nh
    $g = [System.Drawing.Graphics]::FromImage($out)
    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $g.DrawImage($bmp, 0, 0, $nw, $nh)
    $g.Dispose()
    $downscaled = $true
  }
  $ms = New-Object System.IO.MemoryStream
  $out.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
  $b64 = [Convert]::ToBase64String($ms.ToArray())
  $ms.Dispose()
  $result = @{ png_b64 = $b64; width = $out.Width; height = $out.Height; downscaled = $downscaled }
  if ($out -ne $bmp) { $out.Dispose() }
  return $result
}

function Capture-Rect($x, $y, $w, $h) {
  $bmp = New-Object System.Drawing.Bitmap ([int]$w), ([int]$h)
  $g = [System.Drawing.Graphics]::FromImage($bmp)
  $g.CopyFromScreen([int]$x, [int]$y, 0, 0, $bmp.Size)
  $g.Dispose()
  return $bmp
}

# ---------------------------------------------------------------- windows / apps

function Window-Rect($hwnd) {
  $r = New-Object Aanya.Native+RECT
  if (-not [Aanya.Native]::GetWindowRect($hwnd, [ref]$r)) { return $null }
  return @{ x = $r.Left; y = $r.Top; w = ($r.Right - $r.Left); h = ($r.Bottom - $r.Top) }
}

function All-Windows {
  $out = @()
  foreach ($p in (Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle })) {
    $rect = Window-Rect $p.MainWindowHandle
    $entry = @{
      app = $p.ProcessName; pid = $p.Id; title = $p.MainWindowTitle
      hwnd = [int64]$p.MainWindowHandle
      minimized = [bool][Aanya.Native]::IsIconic($p.MainWindowHandle)
    }
    if ($rect) { $entry.x = $rect.x; $entry.y = $rect.y; $entry.w = $rect.w; $entry.h = $rect.h }
    $out += $entry
  }
  return $out
}

function Frontmost {
  $h = [Aanya.Native]::GetForegroundWindow()
  if ($h -eq [IntPtr]::Zero) { return $null }
  $procId = [uint32]0
  [Aanya.Native]::GetWindowThreadProcessId($h, [ref]$procId) | Out-Null
  $p = $null
  try { $p = Get-Process -Id $procId -ErrorAction Stop } catch {}
  $name = if ($p) { $p.ProcessName } else { '' }
  $title = if ($p) { $p.MainWindowTitle } else { '' }
  return @{ name = $name; pid = [int]$procId; title = $title; hwnd = [int64]$h }
}

# Resolve an app by name (case-insensitive exact on process name, then substring
# on process name or window title). Returns the first matching window entry.
function Resolve-App($appName, $windowTitle) {
  $wins = All-Windows
  if (-not $appName) {
    $f = Frontmost
    if (-not $f) { return $null }
    $match = $wins | Where-Object { $_.pid -eq $f.pid } | Select-Object -First 1
    if ($match) { return $match }
    return @{ app = $f.name; pid = $f.pid; title = $f.title; hwnd = $f.hwnd }
  }
  $want = $appName.Trim().ToLower()
  $want2 = $want -replace '\.exe$', ''
  $cands = $wins | Where-Object { $_.app.ToLower() -eq $want2 }
  if (-not $cands) { $cands = $wins | Where-Object { $_.app.ToLower().Contains($want2) -or $_.title.ToLower().Contains($want) } }
  if ($windowTitle) {
    $wt = $windowTitle.ToLower()
    $byTitle = $cands | Where-Object { $_.title.ToLower().Contains($wt) }
    if ($byTitle) { $cands = $byTitle }
  }
  return ($cands | Select-Object -First 1)
}

function Activate-Hwnd($hwnd) {
  $h = [IntPtr]$hwnd
  if ([Aanya.Native]::IsIconic($h)) { [Aanya.Native]::ShowWindow($h, 9) | Out-Null }  # SW_RESTORE
  [Aanya.Native]::SetForegroundWindow($h) | Out-Null
  Start-Sleep -Milliseconds 120
}

# ---------------------------------------------------------------- UI Automation

$script:AX_TO_UIA = @{
  'button' = 'Button'; 'textfield' = 'Edit'; 'textarea' = 'Edit'; 'edit' = 'Edit'; 'text' = 'Text';
  'statictext' = 'Text'; 'menuitem' = 'MenuItem'; 'menu' = 'Menu'; 'menubar' = 'MenuBar';
  'checkbox' = 'CheckBox'; 'radiobutton' = 'RadioButton'; 'link' = 'Hyperlink'; 'hyperlink' = 'Hyperlink';
  'combobox' = 'ComboBox'; 'popupbutton' = 'ComboBox'; 'list' = 'List'; 'row' = 'DataItem'; 'listitem' = 'ListItem';
  'cell' = 'DataItem'; 'table' = 'Table'; 'outline' = 'Tree'; 'tree' = 'Tree'; 'window' = 'Window';
  'tab' = 'TabItem'; 'tabgroup' = 'Tab'; 'slider' = 'Slider'; 'image' = 'Image'; 'group' = 'Group';
  'toolbar' = 'ToolBar'; 'scrollbar' = 'ScrollBar'; 'scrollarea' = 'Pane'; 'splitgroup' = 'Pane';
  'progressindicator' = 'ProgressBar'; 'incrementor' = 'Spinner'; 'disclosuretriangle' = 'Button';
  'sheet' = 'Window'; 'dialog' = 'Window'; 'pane' = 'Pane'; 'document' = 'Document'; 'webarea' = 'Document';
}

# Normalise a role filter from AX ('AXButton') or UIA ('Button', 'ControlType.Button') to a UIA type name.
function Norm-Role($role) {
  if (-not $role) { return $null }
  $r = "$role".Trim()
  $r = $r -replace '^(AX|ControlType\.)', ''
  $key = $r.ToLower()
  if ($script:AX_TO_UIA.ContainsKey($key)) { return $script:AX_TO_UIA[$key] }
  return $r
}

function Elem-Type($el) {
  try { return ($el.Current.ControlType.ProgrammaticName -replace '^ControlType\.', '') } catch { return 'Unknown' }
}

function Elem-Value($el) {
  try {
    $vp = $null
    if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) { return $vp.Current.Value }
  } catch {}
  return $null
}

function Elem-Info($el, $nodeId) {
  $info = @{ id = $nodeId; role = (Elem-Type $el) }
  try { $n = $el.Current.Name; if ($n) { $info.title = "$n".Substring(0, [Math]::Min(200, "$n".Length)) } } catch {}
  try { $h = $el.Current.HelpText; if ($h) { $info.description = "$h".Substring(0, [Math]::Min(200, "$h".Length)) } } catch {}
  try { $a = $el.Current.AutomationId; if ($a) { $info.automation_id = "$a" } } catch {}
  $v = Elem-Value $el
  if ($null -ne $v -and "$v" -ne '') { $info.value = "$v".Substring(0, [Math]::Min(200, "$v".Length)) }
  try { $info.enabled = [bool]$el.Current.IsEnabled } catch {}
  try {
    $r = $el.Current.BoundingRectangle
    if (-not $r.IsEmpty -and -not [double]::IsInfinity($r.Width)) {
      $info.position = @([int]$r.X, [int]$r.Y); $info.size = @([int]$r.Width, [int]$r.Height)
    }
  } catch {}
  return $info
}

function Elem-Actions($el) {
  $acts = @()
  foreach ($pair in @(
      @('Invoke', [System.Windows.Automation.InvokePattern]::Pattern),
      @('Toggle', [System.Windows.Automation.TogglePattern]::Pattern),
      @('SetValue', [System.Windows.Automation.ValuePattern]::Pattern),
      @('Select', [System.Windows.Automation.SelectionItemPattern]::Pattern),
      @('ExpandCollapse', [System.Windows.Automation.ExpandCollapsePattern]::Pattern),
      @('Scroll', [System.Windows.Automation.ScrollPattern]::Pattern))) {
    $p = $null
    try { if ($el.TryGetCurrentPattern($pair[1], [ref]$p)) { $acts += $pair[0] } } catch {}
  }
  return @($acts)
}

# Root AutomationElement for an app's main window (or a titled window).
function App-Root($appName, $windowTitle) {
  $w = Resolve-App $appName $windowTitle
  if (-not $w) { return @{ error = "error: no running app matching '$appName' with a window." } }
  $el = $null
  try { $el = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$w.hwnd) } catch {}
  if (-not $el) { return @{ error = "error: could not read the UI Automation tree of $($w.app)." } }
  return @{ root = $el; app = $w }
}

# Walk the control view depth-first. Returns nodes (dotted child-index ids like
# the macOS tool) and a lookup of id -> element.
function Walk-Tree($root, $maxDepth, $maxItems) {
  $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
  $nodes = New-Object System.Collections.ArrayList
  $lookup = @{}
  $stack = New-Object System.Collections.Stack
  $stack.Push(@{ el = $root; id = '0'; depth = 0 })
  while ($stack.Count -gt 0 -and $nodes.Count -lt $maxItems) {
    $cur = $stack.Pop()
    $info = Elem-Info $cur.el $cur.id
    $info.depth = $cur.depth
    [void]$nodes.Add($info)
    $lookup[$cur.id] = $cur.el
    if ($cur.depth -ge $maxDepth) { continue }
    $kids = @()
    try {
      $c = $walker.GetFirstChild($cur.el)
      $i = 0
      while ($null -ne $c -and $i -lt 400) {
        $kids += @{ el = $c; id = "$($cur.id).$i"; depth = ($cur.depth + 1) }
        $c = $walker.GetNextSibling($c)
        $i++
      }
    } catch {}
    for ($k = $kids.Count - 1; $k -ge 0; $k--) { $stack.Push($kids[$k]) }
  }
  return @{ nodes = $nodes; lookup = $lookup }
}

function Resolve-ById($root, $elementId) {
  $parts = "$elementId".Split('.')
  $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
  $el = $root
  for ($d = 1; $d -lt $parts.Count; $d++) {
    $idx = [int]$parts[$d]
    $c = $walker.GetFirstChild($el)
    for ($i = 0; $i -lt $idx -and $null -ne $c; $i++) { $c = $walker.GetNextSibling($c) }
    if ($null -eq $c) { return $null }
    $el = $c
  }
  return $el
}

# Find elements matching role/title/description (case-insensitive substrings).
function Find-Elements($root, $role, $title, $description, $maxDepth, $maxItems) {
  $want = Norm-Role $role
  $t = if ($title) { "$title".ToLower() } else { $null }
  $d = if ($description) { "$description".ToLower() } else { $null }
  $walk = Walk-Tree $root $maxDepth $maxItems
  $found = @()
  foreach ($n in $walk.nodes) {
    if ($want -and -not ("$($n.role)".ToLower() -eq $want.ToLower())) { continue }
    if ($t) {
      $hay = ("$($n.title) $($n.value)").ToLower()
      if (-not $hay.Contains($t)) { continue }
    }
    if ($d) {
      $hay2 = ("$($n.description) $($n.title)").ToLower()
      if (-not $hay2.Contains($d)) { continue }
    }
    $found += @{ info = $n; el = $walk.lookup[$n.id] }
  }
  return @($found)
}

function Locate($a) {
  $appName = Arg $a'app_name'
  $windowTitle = Arg $a'window_title'
  $r = App-Root $appName $windowTitle
  if ($r.error) { return $r }
  $elementId = Arg $a'element_id'
  if ($elementId) {
    $el = Resolve-ById $r.root $elementId
    if (-not $el) { return @{ error = "error: element_id '$elementId' does not resolve in $($r.app.app) (the UI may have changed — re-run read_ui_tree)." } }
    return @{ el = $el; info = (Elem-Info $el "$elementId"); app = $r.app }
  }
  $role = Arg $a'role'; $title = Arg $a'title'; $desc = Arg $a'description'
  if (-not $role -and -not $title -and -not $desc) { return @{ error = 'error: give element_id, or at least one of role / title / description.' } }
  $idx = [int](Arg $a'index' 0)
  $m = Find-Elements $r.root $role $title $desc 24 1500
  if ($m.Count -eq 0) {
    return @{ error = "error: no element in $($r.app.app) matches role=$role title=$title description=$desc. Try read_ui_tree (deeper max_depth for web/Electron apps) or look_at_screen." }
  }
  if ($idx -ge $m.Count) { return @{ error = "error: only $($m.Count) element(s) match; index $idx is out of range." } }
  $hit = $m[$idx]
  return @{ el = $hit.el; info = $hit.info; app = $r.app; count = $m.Count }
}

# ---------------------------------------------------------------- input

$script:VK = @{
  'return' = 0x0D; 'enter' = 0x0D; 'tab' = 0x09; 'escape' = 0x1B; 'esc' = 0x1B; 'space' = 0x20;
  'delete' = 0x2E; 'del' = 0x2E; 'backspace' = 0x08; 'home' = 0x24; 'end' = 0x23;
  'pageup' = 0x21; 'pagedown' = 0x22; 'left' = 0x25; 'up' = 0x26; 'right' = 0x27; 'down' = 0x28;
  'insert' = 0x2D; 'printscreen' = 0x2C; 'capslock' = 0x14;
  'f1' = 0x70; 'f2' = 0x71; 'f3' = 0x72; 'f4' = 0x73; 'f5' = 0x74; 'f6' = 0x75; 'f7' = 0x76; 'f8' = 0x77;
  'f9' = 0x78; 'f10' = 0x79; 'f11' = 0x7A; 'f12' = 0x7B;
}
$script:MOD = @{ 'ctrl' = 0x11; 'control' = 0x11; 'cmd' = 0x11; 'command' = 0x11; 'shift' = 0x10; 'alt' = 0x12; 'opt' = 0x12; 'option' = 0x12; 'win' = 0x5B; 'super' = 0x5B; 'meta' = 0x5B }

function Key-Code($name) {
  $k = "$name".Trim().ToLower()
  if ($script:VK.ContainsKey($k)) { return $script:VK[$k] }
  if ($k.Length -eq 1) {
    $vk = [Aanya.Native]::VkKeyScan([char]$k)
    if ($vk -ne -1) { return ($vk -band 0xFF) }
  }
  return $null
}

function Press-Keys($keys) {
  $parts = "$keys".Split('+') | ForEach-Object { $_.Trim() } | Where-Object { $_ }
  $mods = @(); $main = $null
  foreach ($p in $parts) {
    if ($script:MOD.ContainsKey($p.ToLower())) { $mods += $script:MOD[$p.ToLower()] } else { $main = $p }
  }
  if (-not $main -and $mods.Count -eq 0) { throw "no key in '$keys'" }
  $code = if ($main) { Key-Code $main } else { $null }
  if ($main -and $null -eq $code) { throw "unknown key '$main'" }
  foreach ($m in $mods) { [Aanya.Native]::keybd_event([byte]$m, 0, 0, [UIntPtr]::Zero) }
  if ($null -ne $code) {
    [Aanya.Native]::keybd_event([byte]$code, 0, 0, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 20
    [Aanya.Native]::keybd_event([byte]$code, 0, 2, [UIntPtr]::Zero)  # KEYEVENTF_KEYUP
  }
  for ($i = $mods.Count - 1; $i -ge 0; $i--) { [Aanya.Native]::keybd_event([byte]$mods[$i], 0, 2, [UIntPtr]::Zero) }
}

function Escape-SendKeys($text) {
  $sb = New-Object System.Text.StringBuilder
  foreach ($ch in "$text".ToCharArray()) {
    switch ($ch) {
      "`n" { [void]$sb.Append('{ENTER}') }
      "`r" { }
      "`t" { [void]$sb.Append('{TAB}') }
      default {
        if ('+^%~(){}[]'.Contains($ch)) { [void]$sb.Append('{' + $ch + '}') } else { [void]$sb.Append($ch) }
      }
    }
  }
  return $sb.ToString()
}

function Mouse-Click($x, $y, $button, $clicks) {
  [Aanya.Native]::SetCursorPos([int]$x, [int]$y) | Out-Null
  Start-Sleep -Milliseconds 30
  $down = 0x0002; $up = 0x0004
  if ("$button" -eq 'right') { $down = 0x0008; $up = 0x0010 }
  $n = [Math]::Max(1, [int]$clicks)
  for ($i = 0; $i -lt $n; $i++) {
    [Aanya.Native]::mouse_event($down, 0, 0, 0, [UIntPtr]::Zero)
    [Aanya.Native]::mouse_event($up, 0, 0, 0, [UIntPtr]::Zero)
    if ($i -lt $n - 1) { Start-Sleep -Milliseconds 60 }
  }
}

# ---------------------------------------------------------------- OCR (Windows.Media.Ocr)

$script:OcrReady = $null
function Ocr-Image($pngBytes, $offX, $offY) {
  if ($script:OcrReady -eq $false) { throw 'ocr unavailable on this Windows' }
  try {
    if ($null -eq $script:OcrReady) {
      Add-Type -AssemblyName System.Runtime.WindowsRuntime
      $null = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
      $null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Foundation,ContentType=WindowsRuntime]
      $null = [Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Foundation,ContentType=WindowsRuntime]
      $null = [Windows.Storage.Streams.DataWriter,Windows.Foundation,ContentType=WindowsRuntime]
      $script:AsTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
          $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
        })[0]
      $script:OcrReady = $true
    }
    function Await($op, $type) {
      $m = $script:AsTask.MakeGenericMethod($type)
      $t = $m.Invoke($null, @($op)); $t.Wait(); return $t.Result
    }
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if (-not $engine) { throw 'no OCR language pack installed' }
    $stream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
    $writer = New-Object Windows.Storage.Streams.DataWriter($stream.GetOutputStreamAt(0))
    $writer.WriteBytes($pngBytes)
    Await $writer.StoreAsync() ([uint32]) | Out-Null
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $words = @()
    foreach ($line in $result.Lines) {
      foreach ($w in $line.Words) {
        $r = $w.BoundingRect
        $words += @{
          text = $w.Text; x = [int]($r.X + $offX); y = [int]($r.Y + $offY); w = [int]$r.Width; h = [int]$r.Height
          cx = [int]($r.X + $offX + $r.Width / 2); cy = [int]($r.Y + $offY + $r.Height / 2); conf = 1.0
          line = $line.Text
        }
      }
    }
    return $words
  } catch {
    if ($null -eq $script:OcrReady) { $script:OcrReady = $false }
    throw "ocr unavailable: $($_.Exception.Message)"
  }
}

# ---------------------------------------------------------------- ops

function Op-ScreenCapture($a) {
  $vs = Virtual-Screen
  $region = Arg $a'region'
  $x = $vs.x; $y = $vs.y; $w = $vs.w; $h = $vs.h
  if ($region -and $region -is [System.Management.Automation.PSCustomObject]) {
    $x = [int](Arg $region 'x' $x); $y = [int](Arg $region 'y' $y)
    $w = [int](Arg $region 'w' $w); $h = [int](Arg $region 'h' $h)
  }
  if ($w -le 0 -or $h -le 0) { throw 'empty capture region' }
  $bmp = Capture-Rect $x $y $w $h
  try {
    $png = Bitmap-ToPng $bmp ([int](Arg $a'max_edge' 0))
    $png.screen = @{ x = $vs.x; y = $vs.y; width = $vs.w; height = $vs.h }
    $png.captured = @{ x = $x; y = $y; width = $w; height = $h }
    return $png
  } finally { $bmp.Dispose() }
}

function Op-Image($a) {
  $path = Arg $a'path'
  if (-not $path) { throw "'path' is required" }
  if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "no such file: $path" }
  $img = [System.Drawing.Image]::FromFile($path)
  try {
    $bmp = New-Object System.Drawing.Bitmap $img
    try {
      $png = Bitmap-ToPng $bmp ([int](Arg $a'max_edge' 0))
      $png.orig_width = $img.Width; $png.orig_height = $img.Height
      return $png
    } finally { $bmp.Dispose() }
  } finally { $img.Dispose() }
}

function Op-Ocr($a) {
  $cap = Op-ScreenCapture $a
  $bytes = [Convert]::FromBase64String($cap.png_b64)
  $words = Ocr-Image $bytes $cap.captured.x $cap.captured.y
  return @{ words = $words; screen = $cap.screen }
}

function Handle($req) {
  $id = $req.id
  $op = "$($req.op)"
  $a = $req.args
  switch ($op) {
    'ping' { return @{ version = $script:Version; platform = 'win32'; pid = $PID; dpi_aware = $true } }
    'screen_capture' { return Op-ScreenCapture $a }
    'image' { return Op-Image $a }
    'ocr' { return Op-Ocr $a }
    'list_apps' {
      $apps = @{}
      foreach ($w in All-Windows) { if (-not $apps.ContainsKey($w.app)) { $apps[$w.app] = @{ name = $w.app; pid = $w.pid; title = $w.title } } }
      return @{ apps = @($apps.Values) }
    }
    'list_windows' {
      $wins = All-Windows
      $an = Arg $a 'app_name'
      if ($an) { $want = $an.ToLower() -replace '\.exe$', ''; $wins = $wins | Where-Object { $_.app.ToLower().Contains($want) } }
      return @{ windows = @($wins) }
    }
    'frontmost' { $f = Frontmost; if (-not $f) { throw 'no foreground window' }; return @{ app = $f } }
    'activate' {
      $w = Resolve-App (Arg $a 'app_name') (Arg $a 'window_title')
      if (-not $w) { throw "no running app matching '$(Arg $a 'app_name')'" }
      Activate-Hwnd $w.hwnd
      return @{ activated = $w.app; pid = $w.pid; title = $w.title }
    }
    'launch' {
      $name = Arg $a 'app_name'
      if (-not $name) { throw "'app_name' is required" }
      $existing = Resolve-App $name $null
      if ($existing) { return @{ already_running = $true; app = $existing.app; pid = $existing.pid } }
      Start-Process -FilePath $name -WindowStyle Normal | Out-Null
      Start-Sleep -Milliseconds 1500
      $now = Resolve-App $name $null
      if ($now) { return @{ launched = $true; app = $now.app; pid = $now.pid } }
      return @{ launched = $true; app = $name; note = "launch was accepted but no window appeared yet" }
    }
    'ui_tree' {
      $r = App-Root (Arg $a 'app_name') (Arg $a 'window_title')
      if ($r.error) { throw $r.error }
      $depth = [int](Arg $a 'max_depth' 16); $items = [int](Arg $a 'max_items' 400)
      $walk = Walk-Tree $r.root $depth $items
      if ($walk.nodes.Count -eq 0) { throw "$($r.app.app) exposes no UI Automation elements. Try look_at_screen." }
      return @{ app = $r.app.app; pid = $r.app.pid; count = $walk.nodes.Count; truncated = ($walk.nodes.Count -ge $items); elements = @($walk.nodes) }
    }
    'find' {
      $loc = Locate $a
      if ($loc.error) { throw $loc.error }
      $info = $loc.info; $info.app = $loc.app.app
      $acts = Elem-Actions $loc.el; if ($acts.Count -gt 0) { $info.actions = $acts }
      if ($loc.count) { $info.match_count = $loc.count }
      return $info
    }
    'click_element' {
      $loc = Locate $a
      if ($loc.error) { throw $loc.error }
      $el = $loc.el; $info = $loc.info
      $silent = [bool](Arg $a 'silent' $false)
      $button = "$(Arg $a 'button' 'left')"; $clicks = [int](Arg $a 'clicks' 1)
      $label = if ($info.title) { $info.title } elseif ($info.description) { $info.description } else { $info.role }
      # Accessibility patterns first: exact and never move the mouse.
      if ($button -eq 'left' -and $clicks -eq 1) {
        $p = $null
        if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$p)) { $p.Invoke(); return @{ clicked = $label; id = $info.id; app = $loc.app.app; method = 'uia:Invoke' } }
        if ($el.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$p)) { $p.Toggle(); return @{ clicked = $label; id = $info.id; app = $loc.app.app; method = 'uia:Toggle' } }
        if ($el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$p)) { $p.Select(); return @{ clicked = $label; id = $info.id; app = $loc.app.app; method = 'uia:Select' } }
        if ($el.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$p)) {
          if ($p.Current.ExpandCollapseState -eq 'Collapsed') { $p.Expand() } else { $p.Collapse() }
          return @{ clicked = $label; id = $info.id; app = $loc.app.app; method = 'uia:ExpandCollapse' }
        }
      }
      if (-not $info.position) {
        if ($silent) { throw "unsupported: silent interaction not supported — element $($info.id) ($label) has no invokable pattern and no on-screen position. Pass activate=true or operate on the frontmost app." }
        throw "error: element $($info.id) ($label) has no on-screen position to click."
      }
      if ($silent -and -not [bool](Arg $a 'activate' $false)) {
        throw "unsupported: silent click not supported for element $($info.id) ($label) — it needs a real mouse click, which focuses its window. Pass activate=true to allow that."
      }
      Activate-Hwnd $loc.app.hwnd
      $cx = [int]($info.position[0] + $info.size[0] / 2); $cy = [int]($info.position[1] + $info.size[1] / 2)
      Mouse-Click $cx $cy $button $clicks
      return @{ clicked = $label; id = $info.id; app = $loc.app.app; coords = @($cx, $cy); method = 'mouse' }
    }
    'type_into' {
      $loc = Locate $a
      if ($loc.error) { throw $loc.error }
      $text = "$(Arg $a 'text' '')"
      $silent = [bool](Arg $a 'silent' $false)
      $label = if ($loc.info.title) { $loc.info.title } else { $loc.info.role }
      $vp = $null
      if ($loc.el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp) -and -not $vp.Current.IsReadOnly) {
        $vp.SetValue($text)
        return @{ typed_chars = $text.Length; into = $label; id = $loc.info.id; app = $loc.app.app; method = 'uia:SetValue' }
      }
      if ($silent -and -not [bool](Arg $a 'activate' $false)) {
        throw "unsupported: silent typing not supported — the field has no settable UIA value. Pass activate=true to allow focusing the app."
      }
      Activate-Hwnd $loc.app.hwnd
      try { $loc.el.SetFocus() } catch {}
      Start-Sleep -Milliseconds 80
      [System.Windows.Forms.SendKeys]::SendWait((Escape-SendKeys $text))
      return @{ typed_chars = $text.Length; into = $label; id = $loc.info.id; app = $loc.app.app; method = 'keys' }
    }
    'key_combo' {
      $keys = Arg $a 'keys'
      if (-not $keys) { throw "'keys' is required" }
      $an = Arg $a 'app_name'
      if ($an) { $w = Resolve-App $an $null; if ($w) { Activate-Hwnd $w.hwnd } }
      Press-Keys $keys
      return @{ pressed = "$keys" }
    }
    'move_mouse' { [Aanya.Native]::SetCursorPos([int](Arg $a 'x' 0), [int](Arg $a 'y' 0)) | Out-Null; return @{ moved_to = @([int](Arg $a 'x' 0), [int](Arg $a 'y' 0)) } }
    'click_at' {
      $x = [int](Arg $a 'x' 0); $y = [int](Arg $a 'y' 0)
      Mouse-Click $x $y "$(Arg $a 'button' 'left')" ([int](Arg $a 'clicks' 1))
      return @{ clicked_at = @($x, $y); button = "$(Arg $a 'button' 'left')" }
    }
    'type_text' {
      $text = "$(Arg $a 'text' '')"
      [System.Windows.Forms.SendKeys]::SendWait((Escape-SendKeys $text))
      return @{ typed_chars = $text.Length }
    }
    'scroll' {
      $x = Arg $a 'x'; $y = Arg $a 'y'
      if ($null -ne $x -and $null -ne $y) { [Aanya.Native]::SetCursorPos([int]$x, [int]$y) | Out-Null; Start-Sleep -Milliseconds 20 }
      $delta = [int](Arg $a 'delta_y' 3); $n = [Math]::Max(1, [int](Arg $a 'clicks' 1))
      for ($i = 0; $i -lt $n; $i++) { [Aanya.Native]::mouse_event(0x0800, 0, 0, ($delta * 120), [UIntPtr]::Zero); Start-Sleep -Milliseconds 30 }
      return @{ scrolled = $delta; times = $n }
    }
    default { throw "unknown op '$op'" }
  }
}

# ---------------------------------------------------------------- main loop

[Console]::Error.WriteLine("[aanya-win-helper] ready v$script:Version pid=$PID")
$in = [Console]::In
while ($true) {
  $line = $in.ReadLine()
  if ($null -eq $line) { break }
  if (-not $line.Trim()) { continue }
  $req = $null
  try { $req = $line | ConvertFrom-Json } catch { Fail $null "bad json: $($_.Exception.Message)"; continue }
  $id = $req.id
  try {
    $res = Handle $req
    if ($null -eq $res) { $res = @{} }
    if ($res -is [hashtable]) { $res.id = $id; $res.ok = $true; Out-Json $res }
    else { Out-Json @{ id = $id; ok = $true; result = $res } }
  } catch {
    $msg = $_.Exception.Message
    if ($msg -notmatch '^(error|unsupported|ocr unavailable):') { $msg = "error: $msg" }
    Fail $id $msg
  }
}
