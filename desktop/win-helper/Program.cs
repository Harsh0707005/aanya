// aanya Windows desktop helper — compiled edition (FlaUI UIA3).
//
// One persistent process speaking JSON lines: {id, op, args} per line on stdin,
// exactly one {id, ok, ...} or {id, ok:false, error} line per request on stdout.
// Started lazily by desktop/lib/win/helper-client.js and kept alive, so the
// UIA3 engine, Drawing and the OCR engine are initialised ONCE and every later
// action is a single round trip.
//
// Ops and response shapes are IDENTICAL to lib/win/aanya-win-helper.ps1 (the
// no-build fallback) — the Node side does not know which one it is talking to.
//
// Hybrid, accessibility-first: ui_tree/find/click_element/type_into act by
// element identity through UI Automation (exact, cheap, no vision), using the
// control patterns (Invoke/Toggle/Select/ExpandCollapse/SetValue) before ever
// moving the mouse. ocr gives precise text boxes for click_text with no
// vision model. Coordinate ops (click_at/move/scroll/type_text) are the
// fallback the brain drives after a screenshot + vision.
//
// Coordinates: the process is made DPI-aware at start so screenshots, UIA
// rectangles and SendInput all agree in PHYSICAL pixels, origin = top-left of
// the virtual screen (which can be negative with a monitor to the left).

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Windows.Forms;
using FlaUI.Core;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using FlaUI.Core.Identifiers;
using FlaUI.UIA3;

namespace Aanya.WinHelper
{
    internal static class Native
    {
        [StructLayout(LayoutKind.Sequential)]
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

        public const int SW_RESTORE = 9;
        public const uint MOUSEEVENTF_LEFTDOWN = 0x0002, MOUSEEVENTF_LEFTUP = 0x0004;
        public const uint MOUSEEVENTF_RIGHTDOWN = 0x0008, MOUSEEVENTF_RIGHTUP = 0x0010;
        public const uint MOUSEEVENTF_WHEEL = 0x0800;
        public const uint KEYEVENTF_KEYUP = 0x0002;
    }

    /// <summary>A request's args as a loosely-typed bag (JSON object or absent).</summary>
    internal sealed class Args
    {
        private readonly JsonElement? _obj;
        public Args(JsonElement? obj) { _obj = obj.HasValue && obj.Value.ValueKind == JsonValueKind.Object ? obj : null; }

        public bool Has(string name) => _obj.HasValue && _obj.Value.TryGetProperty(name, out var v) && v.ValueKind != JsonValueKind.Null;

        public string Str(string name, string dflt = null)
        {
            if (!_obj.HasValue || !_obj.Value.TryGetProperty(name, out var v) || v.ValueKind == JsonValueKind.Null) return dflt;
            return v.ValueKind == JsonValueKind.String ? v.GetString() : v.ToString();
        }

        public int Int(string name, int dflt)
        {
            if (!_obj.HasValue || !_obj.Value.TryGetProperty(name, out var v) || v.ValueKind == JsonValueKind.Null) return dflt;
            if (v.ValueKind == JsonValueKind.Number) return (int)Math.Round(v.GetDouble());
            return int.TryParse(v.ToString(), out var n) ? n : dflt;
        }

        public bool Bool(string name, bool dflt)
        {
            if (!_obj.HasValue || !_obj.Value.TryGetProperty(name, out var v) || v.ValueKind == JsonValueKind.Null) return dflt;
            if (v.ValueKind == JsonValueKind.True) return true;
            if (v.ValueKind == JsonValueKind.False) return false;
            return bool.TryParse(v.ToString(), out var b) ? b : dflt;
        }

        public Args Obj(string name)
        {
            if (!_obj.HasValue || !_obj.Value.TryGetProperty(name, out var v) || v.ValueKind != JsonValueKind.Object) return new Args(null);
            return new Args(v);
        }
    }

    /// <summary>A soft failure whose message is already user-facing ("error: ..." / "unsupported: ...").</summary>
    internal sealed class OpException : Exception { public OpException(string m) : base(m) { } }

    internal sealed class WindowInfo
    {
        public string App; public int Pid; public string Title; public long Hwnd;
        public bool Minimized; public int X, Y, W, H; public bool HasRect;
        public Dictionary<string, object> ToDict()
        {
            var d = new Dictionary<string, object> { ["app"] = App, ["pid"] = Pid, ["title"] = Title, ["hwnd"] = Hwnd, ["minimized"] = Minimized };
            if (HasRect) { d["x"] = X; d["y"] = Y; d["w"] = W; d["h"] = H; }
            return d;
        }
    }

    internal static class Program
    {
        private const string Version = "2-flaui";
        private static UIA3Automation _uia;
        private static readonly object _uiaLock = new object();

        private static UIA3Automation Uia
        {
            get { lock (_uiaLock) { return _uia ?? (_uia = new UIA3Automation()); } }
        }

        [STAThread]
        private static int Main(string[] args)
        {
            try { Native.SetProcessDPIAware(); } catch { }
            Console.OutputEncoding = new UTF8Encoding(false);
            Console.InputEncoding = new UTF8Encoding(false);
            var stdout = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { AutoFlush = true };
            var stdin = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false));
            Console.Error.WriteLine($"[aanya-win-helper] ready v{Version} pid={Process.GetCurrentProcess().Id}");

            string line;
            while ((line = stdin.ReadLine()) != null)
            {
                if (string.IsNullOrWhiteSpace(line)) continue;
                string id = null;
                try
                {
                    using (var doc = JsonDocument.Parse(line))
                    {
                        var root = doc.RootElement;
                        id = root.TryGetProperty("id", out var idEl) ? idEl.ToString() : null;
                        var op = root.TryGetProperty("op", out var opEl) ? opEl.GetString() : "";
                        var a = new Args(root.TryGetProperty("args", out var argsEl) ? argsEl : (JsonElement?)null);
                        var result = Handle(op ?? "", a);
                        result["id"] = id; result["ok"] = true;
                        stdout.WriteLine(JsonSerializer.Serialize(result));
                    }
                }
                catch (Exception ex)
                {
                    var msg = (ex is TargetInvocationExceptionLike) ? ex.Message : (ex.InnerException ?? ex).Message;
                    if (!(msg.StartsWith("error:") || msg.StartsWith("unsupported:") || msg.StartsWith("ocr unavailable:"))) msg = "error: " + msg;
                    stdout.WriteLine(JsonSerializer.Serialize(new Dictionary<string, object> { ["id"] = id, ["ok"] = false, ["error"] = msg }));
                }
            }
            return 0;
        }

        // Marker so the catch above reads naturally; never thrown.
        private sealed class TargetInvocationExceptionLike : Exception { }

        // ------------------------------------------------------------ dispatch

        private static Dictionary<string, object> Handle(string op, Args a)
        {
            switch (op)
            {
                case "ping": return D(("version", Version), ("platform", "win32"), ("pid", Process.GetCurrentProcess().Id), ("dpi_aware", true), ("engine", "uia3-flaui"));
                case "screen_capture": return OpScreenCapture(a);
                case "image": return OpImage(a);
                case "ocr": return OpOcr(a);
                case "list_apps": return OpListApps();
                case "list_windows": return OpListWindows(a);
                case "frontmost": { var f = Frontmost(); if (f == null) throw new OpException("error: no foreground window"); return D(("app", f.ToDict())); }
                case "activate": return OpActivate(a);
                case "launch": return OpLaunch(a);
                case "ui_tree": return OpUiTree(a);
                case "find": return OpFind(a);
                case "click_element": return OpClickElement(a);
                case "type_into": return OpTypeInto(a);
                case "key_combo": return OpKeyCombo(a);
                case "move_mouse": { int x = a.Int("x", 0), y = a.Int("y", 0); Native.SetCursorPos(x, y); return D(("moved_to", new[] { x, y })); }
                case "click_at": { int x = a.Int("x", 0), y = a.Int("y", 0); var btn = a.Str("button", "left"); MouseClick(x, y, btn, a.Int("clicks", 1)); return D(("clicked_at", new[] { x, y }), ("button", btn)); }
                case "type_text": { var t = a.Str("text", ""); SendKeys.SendWait(EscapeSendKeys(t)); return D(("typed_chars", t.Length)); }
                case "scroll": return OpScroll(a);
                default: throw new OpException($"error: unknown op '{op}'");
            }
        }

        private static Dictionary<string, object> D(params (string, object)[] kv)
        {
            var d = new Dictionary<string, object>();
            foreach (var (k, v) in kv) d[k] = v;
            return d;
        }

        // ------------------------------------------------------------ screen / images

        private static Rectangle VirtualScreen() => SystemInformation.VirtualScreen;

        private static Dictionary<string, object> BitmapToPng(Bitmap bmp, int maxEdge)
        {
            var downscaled = false;
            Bitmap outBmp = bmp;
            int longEdge = Math.Max(bmp.Width, bmp.Height);
            if (maxEdge > 0 && longEdge > maxEdge)
            {
                double scale = (double)maxEdge / longEdge;
                int nw = Math.Max(1, (int)Math.Round(bmp.Width * scale)), nh = Math.Max(1, (int)Math.Round(bmp.Height * scale));
                outBmp = new Bitmap(nw, nh);
                using (var g = Graphics.FromImage(outBmp))
                {
                    g.InterpolationMode = InterpolationMode.HighQualityBicubic;
                    g.DrawImage(bmp, 0, 0, nw, nh);
                }
                downscaled = true;
            }
            string b64;
            using (var ms = new MemoryStream()) { outBmp.Save(ms, ImageFormat.Png); b64 = Convert.ToBase64String(ms.ToArray()); }
            var d = D(("png_b64", b64), ("width", outBmp.Width), ("height", outBmp.Height), ("downscaled", downscaled));
            if (!ReferenceEquals(outBmp, bmp)) outBmp.Dispose();
            return d;
        }

        private static Bitmap CaptureRect(int x, int y, int w, int h)
        {
            var bmp = new Bitmap(w, h);
            using (var g = Graphics.FromImage(bmp)) g.CopyFromScreen(x, y, 0, 0, bmp.Size);
            return bmp;
        }

        private static Dictionary<string, object> OpScreenCapture(Args a)
        {
            var vs = VirtualScreen();
            int x = vs.X, y = vs.Y, w = vs.Width, h = vs.Height;
            var region = a.Obj("region");
            if (region.Has("w") || region.Has("h")) { x = region.Int("x", x); y = region.Int("y", y); w = region.Int("w", w); h = region.Int("h", h); }
            if (w <= 0 || h <= 0) throw new OpException("error: empty capture region");
            using (var bmp = CaptureRect(x, y, w, h))
            {
                var d = BitmapToPng(bmp, a.Int("max_edge", 0));
                d["screen"] = D(("x", vs.X), ("y", vs.Y), ("width", vs.Width), ("height", vs.Height));
                d["captured"] = D(("x", x), ("y", y), ("width", w), ("height", h));
                return d;
            }
        }

        private static Dictionary<string, object> OpImage(Args a)
        {
            var path = a.Str("path");
            if (string.IsNullOrWhiteSpace(path)) throw new OpException("error: 'path' is required");
            if (!File.Exists(path)) throw new OpException($"error: no such file: {path}");
            using (var img = Image.FromFile(path))
            using (var bmp = new Bitmap(img))
            {
                var d = BitmapToPng(bmp, a.Int("max_edge", 0));
                d["orig_width"] = img.Width; d["orig_height"] = img.Height;
                return d;
            }
        }

        // ------------------------------------------------------------ windows / apps

        private static WindowInfo WindowOf(Process p)
        {
            var wi = new WindowInfo { App = p.ProcessName, Pid = p.Id, Title = p.MainWindowTitle ?? "", Hwnd = p.MainWindowHandle.ToInt64() };
            try { wi.Minimized = Native.IsIconic(p.MainWindowHandle); } catch { }
            if (Native.GetWindowRect(p.MainWindowHandle, out var r)) { wi.HasRect = true; wi.X = r.Left; wi.Y = r.Top; wi.W = r.Right - r.Left; wi.H = r.Bottom - r.Top; }
            return wi;
        }

        private static List<WindowInfo> AllWindows()
        {
            var list = new List<WindowInfo>();
            foreach (var p in Process.GetProcesses())
            {
                try
                {
                    if (p.MainWindowHandle == IntPtr.Zero || string.IsNullOrEmpty(p.MainWindowTitle)) continue;
                    list.Add(WindowOf(p));
                }
                catch { }
            }
            return list;
        }

        private static WindowInfo Frontmost()
        {
            var h = Native.GetForegroundWindow();
            if (h == IntPtr.Zero) return null;
            Native.GetWindowThreadProcessId(h, out var pid);
            Process p = null;
            try { p = Process.GetProcessById((int)pid); } catch { }
            return new WindowInfo { App = p?.ProcessName ?? "", Pid = (int)pid, Title = p?.MainWindowTitle ?? "", Hwnd = h.ToInt64() };
        }

        private static WindowInfo ResolveApp(string appName, string windowTitle)
        {
            var wins = AllWindows();
            if (string.IsNullOrWhiteSpace(appName))
            {
                var f = Frontmost();
                if (f == null) return null;
                return wins.FirstOrDefault(w => w.Pid == f.Pid) ?? f;
            }
            var want = appName.Trim().ToLowerInvariant();
            var want2 = want.EndsWith(".exe") ? want.Substring(0, want.Length - 4) : want;
            var cands = wins.Where(w => w.App.ToLowerInvariant() == want2).ToList();
            if (cands.Count == 0) cands = wins.Where(w => w.App.ToLowerInvariant().Contains(want2) || (w.Title ?? "").ToLowerInvariant().Contains(want)).ToList();
            if (!string.IsNullOrWhiteSpace(windowTitle))
            {
                var wt = windowTitle.ToLowerInvariant();
                var byTitle = cands.Where(w => (w.Title ?? "").ToLowerInvariant().Contains(wt)).ToList();
                if (byTitle.Count > 0) cands = byTitle;
            }
            return cands.FirstOrDefault();
        }

        private static void ActivateHwnd(long hwnd)
        {
            var h = new IntPtr(hwnd);
            if (Native.IsIconic(h)) Native.ShowWindow(h, Native.SW_RESTORE);
            Native.SetForegroundWindow(h);
            Thread.Sleep(120);
        }

        private static Dictionary<string, object> OpListApps()
        {
            var apps = new Dictionary<string, Dictionary<string, object>>();
            foreach (var w in AllWindows()) if (!apps.ContainsKey(w.App)) apps[w.App] = D(("name", w.App), ("pid", w.Pid), ("title", w.Title));
            return D(("apps", apps.Values.ToList()));
        }

        private static Dictionary<string, object> OpListWindows(Args a)
        {
            var wins = AllWindows();
            var an = a.Str("app_name");
            if (!string.IsNullOrWhiteSpace(an))
            {
                var want = an.ToLowerInvariant(); if (want.EndsWith(".exe")) want = want.Substring(0, want.Length - 4);
                wins = wins.Where(w => w.App.ToLowerInvariant().Contains(want)).ToList();
            }
            return D(("windows", wins.Select(w => w.ToDict()).ToList()));
        }

        private static Dictionary<string, object> OpActivate(Args a)
        {
            var w = ResolveApp(a.Str("app_name"), a.Str("window_title"));
            if (w == null) throw new OpException($"error: no running app matching '{a.Str("app_name")}'");
            ActivateHwnd(w.Hwnd);
            return D(("activated", w.App), ("pid", w.Pid), ("title", w.Title));
        }

        private static Dictionary<string, object> OpLaunch(Args a)
        {
            var name = a.Str("app_name");
            if (string.IsNullOrWhiteSpace(name)) throw new OpException("error: 'app_name' is required");
            var existing = ResolveApp(name, null);
            if (existing != null) return D(("already_running", true), ("app", existing.App), ("pid", existing.Pid));
            try { Process.Start(new ProcessStartInfo(name) { UseShellExecute = true }); }
            catch (Exception ex) { throw new OpException($"error: could not launch '{name}': {ex.Message}"); }
            Thread.Sleep(1500);
            var now = ResolveApp(name, null);
            if (now != null) return D(("launched", true), ("app", now.App), ("pid", now.Pid));
            return D(("launched", true), ("app", name), ("note", "launch was accepted but no window appeared yet"));
        }

        // ------------------------------------------------------------ UI Automation (UIA3 / FlaUI)

        private static readonly Dictionary<string, ControlType> AxToUia = new Dictionary<string, ControlType>(StringComparer.OrdinalIgnoreCase)
        {
            ["button"] = ControlType.Button, ["textfield"] = ControlType.Edit, ["textarea"] = ControlType.Edit, ["edit"] = ControlType.Edit,
            ["text"] = ControlType.Text, ["statictext"] = ControlType.Text, ["menuitem"] = ControlType.MenuItem, ["menu"] = ControlType.Menu,
            ["menubar"] = ControlType.MenuBar, ["checkbox"] = ControlType.CheckBox, ["radiobutton"] = ControlType.RadioButton,
            ["link"] = ControlType.Hyperlink, ["hyperlink"] = ControlType.Hyperlink, ["combobox"] = ControlType.ComboBox,
            ["popupbutton"] = ControlType.ComboBox, ["list"] = ControlType.List, ["row"] = ControlType.DataItem, ["listitem"] = ControlType.ListItem,
            ["cell"] = ControlType.DataItem, ["dataitem"] = ControlType.DataItem, ["table"] = ControlType.Table, ["datagrid"] = ControlType.DataGrid,
            ["outline"] = ControlType.Tree, ["tree"] = ControlType.Tree, ["treeitem"] = ControlType.TreeItem, ["window"] = ControlType.Window,
            ["tab"] = ControlType.TabItem, ["tabitem"] = ControlType.TabItem, ["tabgroup"] = ControlType.Tab, ["slider"] = ControlType.Slider,
            ["image"] = ControlType.Image, ["group"] = ControlType.Group, ["toolbar"] = ControlType.ToolBar, ["scrollbar"] = ControlType.ScrollBar,
            ["scrollarea"] = ControlType.Pane, ["splitgroup"] = ControlType.Pane, ["pane"] = ControlType.Pane, ["progressindicator"] = ControlType.ProgressBar,
            ["progressbar"] = ControlType.ProgressBar, ["incrementor"] = ControlType.Spinner, ["spinner"] = ControlType.Spinner,
            ["disclosuretriangle"] = ControlType.Button, ["sheet"] = ControlType.Window, ["dialog"] = ControlType.Window,
            ["document"] = ControlType.Document, ["webarea"] = ControlType.Document, ["header"] = ControlType.Header, ["headeritem"] = ControlType.HeaderItem,
            ["separator"] = ControlType.Separator, ["splitbutton"] = ControlType.SplitButton, ["tooltip"] = ControlType.ToolTip,
            ["custom"] = ControlType.Custom, ["titlebar"] = ControlType.TitleBar, ["statusbar"] = ControlType.StatusBar, ["calendar"] = ControlType.Calendar,
        };

        /// <summary>Role filter from AX ('AXButton') or UIA ('Button', 'ControlType.Button') to a UIA ControlType, or null for "any".</summary>
        private static ControlType? NormRole(string role)
        {
            if (string.IsNullOrWhiteSpace(role)) return null;
            var r = role.Trim();
            if (r.StartsWith("AX", StringComparison.Ordinal)) r = r.Substring(2);
            if (r.StartsWith("ControlType.", StringComparison.OrdinalIgnoreCase)) r = r.Substring("ControlType.".Length);
            if (AxToUia.TryGetValue(r, out var ct)) return ct;
            if (Enum.TryParse<ControlType>(r, true, out var parsed)) return parsed;
            throw new OpException($"error: unknown role '{role}'. Use a UIA control type (Button, Edit, MenuItem, CheckBox, ListItem, Hyperlink, ...) or an AX name like AXButton.");
        }

        private sealed class Node
        {
            public string Id; public AutomationElement El; public int Depth;
            public Dictionary<string, object> Info;
        }

        private static string Truncate(string s, int n = 200) => string.IsNullOrEmpty(s) ? s : (s.Length <= n ? s : s.Substring(0, n));

        /// <summary>Element info in the macOS tool's shape: id, role, title, description, value, enabled, position, size (+automation_id).</summary>
        private static Dictionary<string, object> ElemInfo(AutomationElement el, string id)
        {
            var info = D(("id", id));
            try { info["role"] = el.ControlType.ToString(); } catch { info["role"] = "Unknown"; }
            try { var n = el.Name; if (!string.IsNullOrEmpty(n)) info["title"] = Truncate(n); } catch { }
            try { var h = el.HelpText; if (!string.IsNullOrEmpty(h)) info["description"] = Truncate(h); } catch { }
            try { var aid = el.AutomationId; if (!string.IsNullOrEmpty(aid)) info["automation_id"] = aid; } catch { }
            try
            {
                var vp = el.Patterns.Value.PatternOrDefault;
                if (vp != null) { var v = vp.Value.ValueOrDefault; if (!string.IsNullOrEmpty(v)) info["value"] = Truncate(v); }
            }
            catch { }
            try { info["enabled"] = el.IsEnabled; } catch { }
            try
            {
                var r = el.BoundingRectangle;
                if (r.Width > 0 && r.Height > 0) { info["position"] = new[] { r.X, r.Y }; info["size"] = new[] { r.Width, r.Height }; }
            }
            catch { }
            return info;
        }

        private static List<string> ElemActions(AutomationElement el)
        {
            var acts = new List<string>();
            try { if (el.Patterns.Invoke.IsSupported) acts.Add("Invoke"); } catch { }
            try { if (el.Patterns.Toggle.IsSupported) acts.Add("Toggle"); } catch { }
            try { if (el.Patterns.Value.IsSupported) acts.Add("SetValue"); } catch { }
            try { if (el.Patterns.SelectionItem.IsSupported) acts.Add("Select"); } catch { }
            try { if (el.Patterns.ExpandCollapse.IsSupported) acts.Add("ExpandCollapse"); } catch { }
            try { if (el.Patterns.Scroll.IsSupported) acts.Add("Scroll"); } catch { }
            try { if (el.Patterns.Text.IsSupported) acts.Add("Text"); } catch { }
            return acts;
        }

        private sealed class AppRoot { public AutomationElement Root; public WindowInfo App; }

        /// <summary>
        /// The app's main window (or a titled window) as a UIA3 element. Chromium/
        /// Electron apps build their accessibility tree only once a client asks, so a
        /// thin first answer is retried after a short pause — the equivalent of the
        /// macOS tool switching the app's AX tree on.
        /// </summary>
        private static AppRoot AppRootFor(string appName, string windowTitle)
        {
            var w = ResolveApp(appName, windowTitle);
            if (w == null) throw new OpException($"error: no running app matching '{appName}' with a window.");
            AutomationElement root = null;
            try { root = Uia.FromHandle(new IntPtr(w.Hwnd)); } catch { }
            if (root == null) throw new OpException($"error: could not read the UI Automation tree of {w.App}.");
            try
            {
                var kids = root.FindAllChildren();
                if (kids == null || kids.Length == 0) { Thread.Sleep(350); root = Uia.FromHandle(new IntPtr(w.Hwnd)); }
            }
            catch { }
            return new AppRoot { Root = root, App = w };
        }

        /// <summary>
        /// Depth-first walk of the control view with the macOS tool's dotted ids
        /// ('0.3.1'). A cache request fetches the properties we read in ONE
        /// cross-process call per element instead of one per property.
        /// </summary>
        private static (List<Node> nodes, Dictionary<string, AutomationElement> lookup) WalkTree(AutomationElement root, int maxDepth, int maxItems)
        {
            var nodes = new List<Node>();
            var lookup = new Dictionary<string, AutomationElement>();
            var walker = Uia.TreeWalkerFactory.GetControlViewWalker();
            var stack = new Stack<Node>();
            stack.Push(new Node { El = root, Id = "0", Depth = 0 });
            var cr = new CacheRequest { TreeScope = TreeScope.Element, AutomationElementMode = AutomationElementMode.Full };
            foreach (var p in new PropertyId[] { Uia.PropertyLibrary.Element.Name, Uia.PropertyLibrary.Element.ControlType, Uia.PropertyLibrary.Element.AutomationId,
                                                  Uia.PropertyLibrary.Element.BoundingRectangle, Uia.PropertyLibrary.Element.IsEnabled, Uia.PropertyLibrary.Element.HelpText })
                cr.Add(p);
            using (cr.Activate())
            {
                while (stack.Count > 0 && nodes.Count < maxItems)
                {
                    var cur = stack.Pop();
                    cur.Info = ElemInfo(cur.El, cur.Id);
                    cur.Info["depth"] = cur.Depth;
                    nodes.Add(cur);
                    lookup[cur.Id] = cur.El;
                    if (cur.Depth >= maxDepth) continue;
                    var kids = new List<Node>();
                    try
                    {
                        var c = walker.GetFirstChild(cur.El);
                        int i = 0;
                        while (c != null && i < 400)
                        {
                            kids.Add(new Node { El = c, Id = cur.Id + "." + i, Depth = cur.Depth + 1 });
                            c = walker.GetNextSibling(c);
                            i++;
                        }
                    }
                    catch { }
                    for (int k = kids.Count - 1; k >= 0; k--) stack.Push(kids[k]);
                }
            }
            return (nodes, lookup);
        }

        private static AutomationElement ResolveById(AutomationElement root, string elementId)
        {
            var parts = elementId.Split('.');
            var walker = Uia.TreeWalkerFactory.GetControlViewWalker();
            var el = root;
            for (int d = 1; d < parts.Length; d++)
            {
                if (!int.TryParse(parts[d], out var idx)) throw new OpException($"error: invalid element_id '{elementId}' — expected a dotted index path like '0.3.1'.");
                var c = walker.GetFirstChild(el);
                for (int i = 0; i < idx && c != null; i++) c = walker.GetNextSibling(c);
                if (c == null) return null;
                el = c;
            }
            return el;
        }

        private sealed class Located { public AutomationElement El; public Dictionary<string, object> Info; public WindowInfo App; public int Count; }

        private static Located Locate(Args a)
        {
            var r = AppRootFor(a.Str("app_name"), a.Str("window_title"));
            var elementId = a.Str("element_id");
            if (!string.IsNullOrWhiteSpace(elementId))
            {
                var el = ResolveById(r.Root, elementId);
                if (el == null) throw new OpException($"error: element_id '{elementId}' does not resolve in {r.App.App} (the UI may have changed — re-run read_ui_tree).");
                return new Located { El = el, Info = ElemInfo(el, elementId), App = r.App, Count = 1 };
            }
            var role = a.Str("role"); var title = a.Str("title"); var desc = a.Str("description");
            if (string.IsNullOrWhiteSpace(role) && string.IsNullOrWhiteSpace(title) && string.IsNullOrWhiteSpace(desc))
                throw new OpException("error: give element_id, or at least one of role / title / description.");
            var want = NormRole(role);
            var t = string.IsNullOrWhiteSpace(title) ? null : title.ToLowerInvariant();
            var d = string.IsNullOrWhiteSpace(desc) ? null : desc.ToLowerInvariant();
            var (nodes, _) = WalkTree(r.Root, 24, 1500);
            var found = new List<Node>();
            foreach (var n in nodes)
            {
                if (want.HasValue && !string.Equals(n.Info.TryGetValue("role", out var rv) ? rv as string : "", want.Value.ToString(), StringComparison.OrdinalIgnoreCase)) continue;
                if (t != null)
                {
                    var hay = ((n.Info.TryGetValue("title", out var tv) ? tv as string : "") + " " + (n.Info.TryGetValue("value", out var vv) ? vv as string : "")).ToLowerInvariant();
                    if (!hay.Contains(t)) continue;
                }
                if (d != null)
                {
                    var hay2 = ((n.Info.TryGetValue("description", out var dv) ? dv as string : "") + " " + (n.Info.TryGetValue("title", out var tv2) ? tv2 as string : "")).ToLowerInvariant();
                    if (!hay2.Contains(d)) continue;
                }
                found.Add(n);
            }
            if (found.Count == 0)
                throw new OpException($"error: no element in {r.App.App} matches role={role} title={title} description={desc}. Try read_ui_tree (deeper max_depth for web/Electron apps) or look_at_screen.");
            int idx = a.Int("index", 0);
            if (idx >= found.Count) throw new OpException($"error: only {found.Count} element(s) match; index {idx} is out of range.");
            var hit = found[idx];
            return new Located { El = hit.El, Info = hit.Info, App = r.App, Count = found.Count };
        }

        private static Dictionary<string, object> OpUiTree(Args a)
        {
            var r = AppRootFor(a.Str("app_name"), a.Str("window_title"));
            int depth = a.Int("max_depth", 16), items = a.Int("max_items", 400);
            var (nodes, _) = WalkTree(r.Root, depth, items);
            if (nodes.Count == 0) throw new OpException($"error: {r.App.App} exposes no UI Automation elements. Try look_at_screen.");
            return D(("app", r.App.App), ("pid", r.App.Pid), ("count", nodes.Count), ("truncated", nodes.Count >= items), ("elements", nodes.Select(n => n.Info).ToList()));
        }

        private static Dictionary<string, object> OpFind(Args a)
        {
            var loc = Locate(a);
            var info = new Dictionary<string, object>(loc.Info) { ["app"] = loc.App.App };
            var acts = ElemActions(loc.El); if (acts.Count > 0) info["actions"] = acts;
            if (loc.Count > 1) info["match_count"] = loc.Count;
            return info;
        }

        private static string LabelOf(Dictionary<string, object> info)
        {
            if (info.TryGetValue("title", out var t) && t is string ts && ts.Length > 0) return ts;
            if (info.TryGetValue("description", out var d) && d is string ds && ds.Length > 0) return ds;
            return info.TryGetValue("role", out var r) ? r as string : "element";
        }

        private static Dictionary<string, object> OpClickElement(Args a)
        {
            var loc = Locate(a);
            var el = loc.El; var info = loc.Info;
            bool silent = a.Bool("silent", false), activate = a.Bool("activate", false);
            var button = a.Str("button", "left"); int clicks = a.Int("clicks", 1);
            var label = LabelOf(info);
            // Accessibility patterns first: exact, and the mouse never moves.
            if (button == "left" && clicks == 1)
            {
                try { var p = el.Patterns.Invoke.PatternOrDefault; if (p != null) { p.Invoke(); return D(("clicked", label), ("id", info["id"]), ("app", loc.App.App), ("method", "uia:Invoke")); } } catch (OpException) { throw; } catch { }
                try { var p = el.Patterns.Toggle.PatternOrDefault; if (p != null) { p.Toggle(); return D(("clicked", label), ("id", info["id"]), ("app", loc.App.App), ("method", "uia:Toggle")); } } catch { }
                try { var p = el.Patterns.SelectionItem.PatternOrDefault; if (p != null) { p.Select(); return D(("clicked", label), ("id", info["id"]), ("app", loc.App.App), ("method", "uia:Select")); } } catch { }
                try
                {
                    var p = el.Patterns.ExpandCollapse.PatternOrDefault;
                    if (p != null)
                    {
                        if (p.ExpandCollapseState.ValueOrDefault == ExpandCollapseState.Collapsed) p.Expand(); else p.Collapse();
                        return D(("clicked", label), ("id", info["id"]), ("app", loc.App.App), ("method", "uia:ExpandCollapse"));
                    }
                }
                catch { }
            }
            if (!info.ContainsKey("position"))
            {
                if (silent) throw new OpException($"unsupported: silent interaction not supported — element {info["id"]} ({label}) has no invokable pattern and no on-screen position. Pass activate=true or operate on the frontmost app.");
                throw new OpException($"error: element {info["id"]} ({label}) has no on-screen position to click.");
            }
            if (silent && !activate)
                throw new OpException($"unsupported: silent click not supported for element {info["id"]} ({label}) — it needs a real mouse click, which focuses its window. Pass activate=true to allow that.");
            ActivateHwnd(loc.App.Hwnd);
            var pos = (int[])info["position"]; var size = (int[])info["size"];
            int cx = pos[0] + size[0] / 2, cy = pos[1] + size[1] / 2;
            MouseClick(cx, cy, button, clicks);
            return D(("clicked", label), ("id", info["id"]), ("app", loc.App.App), ("coords", new[] { cx, cy }), ("method", "mouse"));
        }

        private static Dictionary<string, object> OpTypeInto(Args a)
        {
            var loc = Locate(a);
            var text = a.Str("text", "") ?? "";
            bool silent = a.Bool("silent", false), activate = a.Bool("activate", false);
            var label = LabelOf(loc.Info);
            try
            {
                var vp = loc.El.Patterns.Value.PatternOrDefault;
                if (vp != null && !vp.IsReadOnly.ValueOrDefault)
                {
                    vp.SetValue(text);
                    return D(("typed_chars", text.Length), ("into", label), ("id", loc.Info["id"]), ("app", loc.App.App), ("method", "uia:SetValue"));
                }
            }
            catch { }
            if (silent && !activate)
                throw new OpException("unsupported: silent typing not supported — the field has no settable UIA value. Pass activate=true to allow focusing the app.");
            ActivateHwnd(loc.App.Hwnd);
            try { loc.El.Focus(); } catch { }
            Thread.Sleep(80);
            SendKeys.SendWait(EscapeSendKeys(text));
            return D(("typed_chars", text.Length), ("into", label), ("id", loc.Info["id"]), ("app", loc.App.App), ("method", "keys"));
        }

        // ------------------------------------------------------------ input

        private static readonly Dictionary<string, byte> Vk = new Dictionary<string, byte>(StringComparer.OrdinalIgnoreCase)
        {
            ["return"] = 0x0D, ["enter"] = 0x0D, ["tab"] = 0x09, ["escape"] = 0x1B, ["esc"] = 0x1B, ["space"] = 0x20,
            ["delete"] = 0x2E, ["del"] = 0x2E, ["backspace"] = 0x08, ["home"] = 0x24, ["end"] = 0x23,
            ["pageup"] = 0x21, ["pagedown"] = 0x22, ["left"] = 0x25, ["up"] = 0x26, ["right"] = 0x27, ["down"] = 0x28,
            ["insert"] = 0x2D, ["printscreen"] = 0x2C, ["capslock"] = 0x14,
            ["f1"] = 0x70, ["f2"] = 0x71, ["f3"] = 0x72, ["f4"] = 0x73, ["f5"] = 0x74, ["f6"] = 0x75, ["f7"] = 0x76, ["f8"] = 0x77,
            ["f9"] = 0x78, ["f10"] = 0x79, ["f11"] = 0x7A, ["f12"] = 0x7B,
        };
        private static readonly Dictionary<string, byte> Mod = new Dictionary<string, byte>(StringComparer.OrdinalIgnoreCase)
        {
            ["ctrl"] = 0x11, ["control"] = 0x11, ["cmd"] = 0x11, ["command"] = 0x11, ["shift"] = 0x10,
            ["alt"] = 0x12, ["opt"] = 0x12, ["option"] = 0x12, ["win"] = 0x5B, ["super"] = 0x5B, ["meta"] = 0x5B,
        };

        private static byte? KeyCode(string name)
        {
            var k = name.Trim();
            if (Vk.TryGetValue(k, out var vk)) return vk;
            if (k.Length == 1) { var s = Native.VkKeyScan(k[0]); if (s != -1) return (byte)(s & 0xFF); }
            return null;
        }

        private static void PressKeys(string keys)
        {
            var parts = keys.Split('+').Select(p => p.Trim()).Where(p => p.Length > 0).ToList();
            var mods = new List<byte>(); string main = null;
            foreach (var p in parts) { if (Mod.TryGetValue(p, out var m)) mods.Add(m); else main = p; }
            if (main == null && mods.Count == 0) throw new OpException($"error: no key in '{keys}'");
            byte? code = main != null ? KeyCode(main) : null;
            if (main != null && code == null) throw new OpException($"error: unknown key '{main}'");
            foreach (var m in mods) Native.keybd_event(m, 0, 0, UIntPtr.Zero);
            if (code.HasValue) { Native.keybd_event(code.Value, 0, 0, UIntPtr.Zero); Thread.Sleep(20); Native.keybd_event(code.Value, 0, Native.KEYEVENTF_KEYUP, UIntPtr.Zero); }
            for (int i = mods.Count - 1; i >= 0; i--) Native.keybd_event(mods[i], 0, Native.KEYEVENTF_KEYUP, UIntPtr.Zero);
        }

        private static string EscapeSendKeys(string text)
        {
            var sb = new StringBuilder();
            foreach (var ch in text ?? "")
            {
                if (ch == '\n') sb.Append("{ENTER}");
                else if (ch == '\r') { }
                else if (ch == '\t') sb.Append("{TAB}");
                else if ("+^%~(){}[]".IndexOf(ch) >= 0) sb.Append('{').Append(ch).Append('}');
                else sb.Append(ch);
            }
            return sb.ToString();
        }

        private static void MouseClick(int x, int y, string button, int clicks)
        {
            Native.SetCursorPos(x, y);
            Thread.Sleep(30);
            uint down = Native.MOUSEEVENTF_LEFTDOWN, up = Native.MOUSEEVENTF_LEFTUP;
            if (string.Equals(button, "right", StringComparison.OrdinalIgnoreCase)) { down = Native.MOUSEEVENTF_RIGHTDOWN; up = Native.MOUSEEVENTF_RIGHTUP; }
            int n = Math.Max(1, clicks);
            for (int i = 0; i < n; i++)
            {
                Native.mouse_event(down, 0, 0, 0, UIntPtr.Zero);
                Native.mouse_event(up, 0, 0, 0, UIntPtr.Zero);
                if (i < n - 1) Thread.Sleep(60);
            }
        }

        private static Dictionary<string, object> OpKeyCombo(Args a)
        {
            var keys = a.Str("keys");
            if (string.IsNullOrWhiteSpace(keys)) throw new OpException("error: 'keys' is required");
            var an = a.Str("app_name");
            if (!string.IsNullOrWhiteSpace(an)) { var w = ResolveApp(an, null); if (w != null) ActivateHwnd(w.Hwnd); }
            PressKeys(keys);
            return D(("pressed", keys));
        }

        private static Dictionary<string, object> OpScroll(Args a)
        {
            if (a.Has("x") && a.Has("y")) { Native.SetCursorPos(a.Int("x", 0), a.Int("y", 0)); Thread.Sleep(20); }
            int delta = a.Int("delta_y", 3), n = Math.Max(1, a.Int("clicks", 1));
            for (int i = 0; i < n; i++) { Native.mouse_event(Native.MOUSEEVENTF_WHEEL, 0, 0, delta * 120, UIntPtr.Zero); Thread.Sleep(30); }
            return D(("scrolled", delta), ("times", n));
        }

        // ------------------------------------------------------------ OCR (Windows.Media.Ocr)

        private static Dictionary<string, object> OpOcr(Args a)
        {
            var cap = OpScreenCapture(a);
            var bytes = Convert.FromBase64String((string)cap["png_b64"]);
            var captured = (Dictionary<string, object>)cap["captured"];
            var words = Ocr.Recognize(bytes, (int)captured["x"], (int)captured["y"]);
            return D(("words", words), ("screen", cap["screen"]));
        }
    }

    /// <summary>On-device OCR via the WinRT Windows.Media.Ocr engine (every Windows 10/11).</summary>
    internal static class Ocr
    {
        private static bool? _ready;

        public static List<Dictionary<string, object>> Recognize(byte[] png, int offX, int offY)
        {
            if (_ready == false) throw new OpException("ocr unavailable: no OCR engine on this Windows");
            try
            {
                var engine = global::Windows.Media.Ocr.OcrEngine.TryCreateFromUserProfileLanguages();
                if (engine == null) { _ready = false; throw new OpException("ocr unavailable: no OCR language pack installed"); }
                var task = RecognizeAsync(engine, png);
                task.Wait();
                _ready = true;
                var result = task.Result;
                var words = new List<Dictionary<string, object>>();
                foreach (var line in result.Lines)
                {
                    foreach (var w in line.Words)
                    {
                        var r = w.BoundingRect;
                        words.Add(new Dictionary<string, object>
                        {
                            ["text"] = w.Text, ["x"] = (int)(r.X + offX), ["y"] = (int)(r.Y + offY), ["w"] = (int)r.Width, ["h"] = (int)r.Height,
                            ["cx"] = (int)(r.X + offX + r.Width / 2), ["cy"] = (int)(r.Y + offY + r.Height / 2), ["conf"] = 1.0, ["line"] = line.Text,
                        });
                    }
                }
                return words;
            }
            catch (OpException) { throw; }
            catch (Exception ex)
            {
                if (_ready == null) _ready = false;
                throw new OpException("ocr unavailable: " + (ex.InnerException ?? ex).Message);
            }
        }

        private static async System.Threading.Tasks.Task<global::Windows.Media.Ocr.OcrResult> RecognizeAsync(global::Windows.Media.Ocr.OcrEngine engine, byte[] png)
        {
            using (var ms = new MemoryStream(png))
            {
                var ras = ms.AsRandomAccessStream();
                var decoder = await global::Windows.Graphics.Imaging.BitmapDecoder.CreateAsync(ras);
                var bitmap = await decoder.GetSoftwareBitmapAsync();
                return await engine.RecognizeAsync(bitmap);
            }
        }
    }
}
