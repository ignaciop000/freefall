// The Freefall bar for Windows: type or say a task in a small bar instead of
// a terminal. It shows things and sends your answers, nothing else. Every rule
// (what is captured, what is asked, what is refused) stays in
// freefall-windows.exe, which it starts with --ui (clients/core/src/ui.rs).
//
// Layout and colours follow aalbaydhani's live bar (public #2767, MIT) and the
// macOS app. Build it with build.cmd: the C# 5 compiler that ships with Windows.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Shapes;
using System.Windows.Threading;
using Forms = System.Windows.Forms;
using Path = System.IO.Path;

[assembly: System.Reflection.AssemblyTitle("Freefall")]
[assembly: System.Reflection.AssemblyProduct("Freefall")]
[assembly: System.Reflection.AssemblyVersion("0.3.0.0")]

static class Win32
{
    public delegate bool EnumProc(IntPtr h, IntPtr l);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc p, IntPtr l);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr FindWindowEx(IntPtr p, IntPtr after, string cls, string title);
    [DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr h, int i);
    [DllImport("user32.dll")] public static extern int SetWindowLong(IntPtr h, int i, int v);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool SetWindowDisplayAffinity(IntPtr h, uint a);
    [DllImport("user32.dll")] public static extern IntPtr GetMessageExtraInfo();
    [DllImport("user32.dll")] public static extern bool RegisterHotKey(IntPtr h, int id, uint mods, uint key);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int RegisterWindowMessage(string name);
    [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, int msg, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra);
    [DllImport("dwmapi.dll")] public static extern int DwmGetWindowAttribute(IntPtr h, int a, out int v, int n);
    [DllImport("kernel32.dll")] static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern bool QueryFullProcessImageName(IntPtr h, int f, StringBuilder s, ref int n);

    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
    public static double Scale(Visual v) { var s = PresentationSource.FromVisual(v); return s == null || s.CompositionTarget == null ? 1 : s.CompositionTarget.TransformToDevice.M11; }

    public static string PathOf(uint pid)
    {
        IntPtr p = OpenProcess(0x1000, false, pid);
        if (p == IntPtr.Zero) return null;
        try { var s = new StringBuilder(1024); int n = s.Capacity; return QueryFullProcessImageName(p, 0, s, ref n) ? s.ToString() : null; }
        finally { CloseHandle(p); }
    }

    // A job object: when the bar ends, for any reason, the client and its brain end with it.
    [DllImport("kernel32.dll")] static extern IntPtr CreateJobObject(IntPtr a, string n);
    [DllImport("kernel32.dll")] static extern bool SetInformationJobObject(IntPtr j, int c, ref JobLimits l, int n);
    [DllImport("kernel32.dll", SetLastError = true)] public static extern bool AssignProcessToJobObject(IntPtr j, IntPtr p);
    [DllImport("kernel32.dll")] public static extern bool TerminateJobObject(IntPtr j, uint code);
    [StructLayout(LayoutKind.Sequential)]
    struct JobLimits
    {
        public long PerProcessTime, PerJobTime; public uint Flags; public UIntPtr MinSet, MaxSet; public uint ActiveProcesses;
        public UIntPtr Affinity; public uint Priority, Scheduling;
        public ulong R1, R2, R3, R4, R5, R6; public UIntPtr ProcessMemory, JobMemory, PeakProcess, PeakJob;
    }
    public static IntPtr NewJob()
    {
        IntPtr j = CreateJobObject(IntPtr.Zero, null);
        var l = new JobLimits(); l.Flags = 0x2000; // kill on close
        if (!SetInformationJobObject(j, 9, ref l, Marshal.SizeOf(typeof(JobLimits)))) throw new System.ComponentModel.Win32Exception();
        return j;
    }
}

public class AppItem
{
    public string Exe { get; set; } // null: the whole screen
    public bool Act; // on the whole screen: use the mouse and keyboard, not only plan
    public string Name { get; set; }
    public string Title { get; set; }
    public IntPtr Window;

    // Windows' own surfaces, and the programs the client refuses to bind to.
    static readonly HashSet<string> Skip = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "ApplicationFrameHost", "WindowsTerminal", "TextInputHost", "ShellExperienceHost", "StartMenuExperienceHost", "SearchHost" };

    static bool OnScreen(IntPtr h)
    {
        int cloaked;
        if (!Win32.IsWindowVisible(h) || Win32.IsIconic(h) || (Win32.GetWindowLong(h, -20) & 0x80) != 0) return false;
        return Win32.DwmGetWindowAttribute(h, 14, out cloaked, 4) != 0 || cloaked == 0;
    }

    // The window you used last: the first one behind the bar.
    public static IntPtr Behind()
    {
        IntPtr found = IntPtr.Zero;
        uint me = (uint)Process.GetCurrentProcess().Id;
        Win32.EnumWindows(delegate(IntPtr h, IntPtr l)
        {
            uint pid;
            Win32.GetWindowThreadProcessId(h, out pid);
            if (pid == me || !OnScreen(h) || Win32.GetWindowText(h, new StringBuilder(2), 2) == 0) return true;
            found = h;
            return false;
        }, IntPtr.Zero);
        return found;
    }

    // Open windows, front to back. The client uses an app's frontmost window, so each app is listed once.
    public static List<AppItem> Open()
    {
        var found = new List<AppItem>();
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        uint me = (uint)Process.GetCurrentProcess().Id;
        Win32.EnumWindows(delegate(IntPtr h, IntPtr l)
        {
            if (!OnScreen(h)) return true;
            var title = new StringBuilder(300);
            Win32.GetWindowText(h, title, title.Capacity);
            if (title.Length == 0 || title.ToString() == "Program Manager") return true;
            IntPtr core = Win32.FindWindowEx(h, IntPtr.Zero, "Windows.UI.Core.CoreWindow", null); // a Store app inside its frame
            uint pid;
            Win32.GetWindowThreadProcessId(core != IntPtr.Zero ? core : h, out pid);
            string path = pid == me ? null : Win32.PathOf(pid);
            if (path == null) return true;
            string exe = Path.GetFileNameWithoutExtension(path);
            if (Skip.Contains(exe) || !seen.Add(exe)) return true;
            found.Add(new AppItem { Exe = exe, Name = NameOf(path, exe), Title = title.ToString(), Window = h });
            return true;
        }, IntPtr.Zero);
        return found;
    }

    static string NameOf(string path, string exe)
    {
        try
        {
            string d = (FileVersionInfo.GetVersionInfo(path).FileDescription ?? "").Trim();
            return d.Length == 0 || d.Length > 40 || d.EndsWith(".exe", StringComparison.OrdinalIgnoreCase) ? exe : d; // Notepad calls itself Notepad.exe
        }
        catch (Exception) { return exe; }
    }
}

// One run of freefall-windows.exe --ui: one JSON object per line, both ways.
class Worker
{
    readonly Process p = new Process();
    readonly IntPtr job = Win32.NewJob();
    public event Action<Dictionary<string, object>> Message;
    public event Action Exited;

    // Next to the bar (as installed), or the release build of the checkout the bar was built in.
    public static string Client
    {
        get
        {
            string here = AppDomain.CurrentDomain.BaseDirectory;
            string beside = Path.Combine(here, "freefall-windows.exe"), built = Path.GetFullPath(Path.Combine(here, @"..\..\target\release\freefall-windows.exe"));
            return File.Exists(beside) || !File.Exists(Path.Combine(here, "FreefallBar.cs")) ? beside : built;
        }
    }

    public static string Arguments(AppItem where)
    {
        // A file name holds no quote and no backslash, so quoting it is enough. The task goes through stdin.
        return "--ui --seconds 600 " + (where.Exe != null ? "--mode background --private \"" + where.Exe + "\"" : where.Act ? "--mode drive" : "--mode dry-run");
    }

    public void Start(string task, AppItem where, Dispatcher ui)
    {
        p.StartInfo = new ProcessStartInfo(Client, Arguments(where)) {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8 };
        p.Start();
        // It waits for its task, so nothing has started that the job would miss.
        if (!Win32.AssignProcessToJobObject(job, p.Handle)) { p.Kill(); throw new System.ComponentModel.Win32Exception(); }
        Send(new Dictionary<string, object> { { "task", task } });
        p.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e) { if (!string.IsNullOrEmpty(e.Data)) Post(ui, new Dictionary<string, object> { { "ev", "log" }, { "text", e.Data } }); };
        p.BeginErrorReadLine();
        new Thread(delegate()
        {
            var json = new JavaScriptSerializer();
            string line;
            while ((line = p.StandardOutput.ReadLine()) != null)
            {
                Dictionary<string, object> m;
                try { m = json.Deserialize<Dictionary<string, object>>(line); } catch (Exception) { continue; }
                if (m != null) Post(ui, m);
            }
            p.WaitForExit();
            ui.BeginInvoke(new Action(delegate { if (Exited != null) Exited(); }));
        }) { IsBackground = true }.Start();
    }

    void Post(Dispatcher ui, Dictionary<string, object> m) { ui.BeginInvoke(new Action(delegate { if (Message != null) Message(m); })); }

    void Send(Dictionary<string, object> m)
    {
        try { byte[] b = new UTF8Encoding(false).GetBytes(new JavaScriptSerializer().Serialize(m) + "\n"); p.StandardInput.BaseStream.Write(b, 0, b.Length); p.StandardInput.BaseStream.Flush(); }
        catch (IOException) { } // it has already ended
        catch (InvalidOperationException) { }
    }
    public void Answer(string id, bool yes) { Send(new Dictionary<string, object> { { "answer", id }, { "yes", yes } }); }
    public void Stop() { Send(new Dictionary<string, object> { { "stop", true } }); }
    public void Kill() { Win32.TerminateJobObject(job, 1); }
}

// The drop flies to where each step lands and stays there. Clicks pass through
// it, and Freefall's own screenshots leave it out. It moves nothing: the real
// mouse is the client's. After aalbaydhani's live bar (public #2767, MIT).
class Drop
{
    const double Tip = 80; // where the drop's tip is inside its window
    const int Dots = 12;
    readonly Window w;
    readonly FrameworkElement drop, pause, check;
    readonly Shape body, ripple;
    readonly Ellipse[] trail = new Ellipse[Dots];
    readonly RotateTransform tilt = new RotateTransform();
    readonly DispatcherTimer leave = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(1300) };
    IntPtr hwnd;
    Point from, bend, to, at;
    DateTime begun;
    double ms = 1;
    bool on, flying;

    public Drop()
    {
        w = (Window)XamlReader.Parse(Xaml);
        drop = (FrameworkElement)w.FindName("Body0"); pause = (FrameworkElement)w.FindName("Pause"); check = (FrameworkElement)w.FindName("Check");
        body = (Shape)w.FindName("Body"); ripple = (Shape)w.FindName("Ripple");
        drop.RenderTransform = tilt;
        for (int i = 0; i < Dots; i++) { trail[i] = new Ellipse { Visibility = Visibility.Collapsed, Fill = body.Fill }; ((Canvas)w.Content).Children.Insert(0, trail[i]); }
        leave.Tick += delegate { Hide(); };
        w.SourceInitialized += delegate
        {
            hwnd = new WindowInteropHelper(w).Handle;
            Win32.SetWindowLong(hwnd, -20, Win32.GetWindowLong(hwnd, -20) | 0x80000 | 0x20 | 0x80 | 0x08000000); // layered, click-through, no taskbar, never active
            Win32.SetWindowDisplayAffinity(hwnd, 0x11);
        };
    }

    // x and y are pixels of the screen, as the client counts them.
    public void Go(double x, double y)
    {
        leave.Stop();
        if (!on)
        {
            var p = Forms.Cursor.Position;
            at = new Point(p.X, p.Y);
            w.Left = -6000; w.Show();
            CompositionTarget.Rendering += Frame;
            on = true;
        }
        Wait(false); check.Visibility = Visibility.Collapsed;
        from = at; to = new Point(x, y);
        double dx = to.X - from.X, dy = to.Y - from.Y, d = Math.Max(0.001, Math.Sqrt(dx * dx + dy * dy)), lift = Math.Min(d * 0.22, 110);
        double nx = -dy / d, ny = dx / d;
        if (ny > 0 || (ny == 0 && nx > 0)) { nx = -nx; ny = -ny; } // it always arcs up the screen
        bend = new Point((from.X + to.X) / 2 + nx * lift, (from.Y + to.Y) / 2 + ny * lift);
        begun = DateTime.Now; ms = Math.Max(180, Math.Min(520, 180 + d * 0.3)); flying = true;
    }

    // A question is open: two bars until it is answered.
    public void Wait(bool on) { pause.Visibility = on ? Visibility.Visible : Visibility.Collapsed; }

    public void Done(bool ok)
    {
        if (!on) return;
        Wait(false);
        if (ok) check.Visibility = Visibility.Visible;
        leave.Start(); // stay a moment, then go
    }

    public void Hide()
    {
        leave.Stop();
        if (on) { CompositionTarget.Rendering -= Frame; w.Hide(); on = false; }
    }

    Point Along(double u)
    {
        u = Math.Max(0, Math.Min(1, u));
        double e = u < 0.5 ? 4 * u * u * u : 1 - Math.Pow(-2 * u + 2, 3) / 2, a = (1 - e) * (1 - e), b = 2 * (1 - e) * e, c = e * e;
        return new Point(a * from.X + b * bend.X + c * to.X, a * from.Y + b * bend.Y + c * to.Y);
    }

    void Frame(object s, EventArgs e)
    {
        bool still = !SystemParameters.ClientAreaAnimation; // Windows' own setting for fewer animations
        double t = (DateTime.Now - begun).TotalMilliseconds, u = still ? 1 : Math.Min(1, t / ms), turn = 0;
        at = Along(u);
        if (u < 1)
        {
            Point next = Along(u + 0.01);
            double angle = Math.Atan2(next.Y - at.Y, next.X - at.X) * 180 / Math.PI + 135; // the tip points up and left at rest
            while (angle > 180) angle -= 360;
            turn = Math.Max(-40, Math.Min(40, angle * Math.Sin(Math.PI * u)));
        }
        tilt.Angle = turn;
        double d = Win32.Scale(w);
        for (int i = 0; i < Dots; i++)
        {
            double back = t - (i + 1) * 22, k = i / (Dots - 1.0), size = 7 - 6 * k;
            Point q = Along(back / ms);
            bool show = u < 1 && back > 0;
            trail[i].Visibility = show ? Visibility.Visible : Visibility.Collapsed;
            if (!show) continue;
            trail[i].Width = trail[i].Height = size; trail[i].Opacity = 0.45 * (1 - k);
            Canvas.SetLeft(trail[i], Tip + (q.X - at.X) / d - size / 2); Canvas.SetTop(trail[i], Tip + (q.Y - at.Y) / d - size / 2);
        }
        if (flying && u >= 1) { flying = false; if (!still) Ripple(); }
        Win32.SetWindowPos(hwnd, new IntPtr(-1), (int)(at.X - Tip * d), (int)(at.Y - Tip * d), 0, 0, 0x0001 | 0x0010); // on top, not active
    }

    void Ripple()
    {
        var t = new Duration(TimeSpan.FromMilliseconds(600));
        var grow = new DoubleAnimation(0.4, 1.6, t);
        var r = new ScaleTransform(1, 1);
        ripple.RenderTransform = r;
        r.BeginAnimation(ScaleTransform.ScaleXProperty, grow); r.BeginAnimation(ScaleTransform.ScaleYProperty, grow);
        ripple.BeginAnimation(UIElement.OpacityProperty, new DoubleAnimation(0.8, 0, t));
    }

    const string Xaml = @"<Window xmlns='http://schemas.microsoft.com/winfx/2006/xaml/presentation' xmlns:x='http://schemas.microsoft.com/winfx/2006/xaml'
  Title='Freefall drop' Width='160' Height='160' WindowStyle='None' ResizeMode='NoResize' AllowsTransparency='True' Background='Transparent' Topmost='True' ShowInTaskbar='False' ShowActivated='False' IsHitTestVisible='False' Focusable='False'>
  <Canvas>
    <Ellipse x:Name='Ripple' Canvas.Left='58' Canvas.Top='58' Width='44' Height='44' Stroke='#FF6A35' StrokeThickness='2' Opacity='0' RenderTransformOrigin='0.5,0.5'/>
    <Canvas x:Name='Body0' Canvas.Left='77' Canvas.Top='77' Width='28' Height='28' RenderTransformOrigin='0.107,0.107'>
      <Canvas.Effect><DropShadowEffect BlurRadius='14' ShadowDepth='3' Direction='270' Opacity='0.5' Color='#E8532B'/></Canvas.Effect>
      <Path x:Name='Body' Data='M3,3 L18.43,7.34 A9,9 0 1 1 7.34,18.43 Z'><Path.Fill><LinearGradientBrush EndPoint='1,1'><GradientStop Color='#FF9A6A' Offset='0'/><GradientStop Color='#FF6A35' Offset='0.55'/><GradientStop Color='#E8532B' Offset='1'/></LinearGradientBrush></Path.Fill></Path>
      <Path Data='M3,3 L18.43,7.34 A9,9 0 1 1 7.34,18.43 Z' Stroke='#F2FFFFFF' StrokeThickness='1.6'/>
      <Path x:Name='Pause' Visibility='Collapsed' Data='M14,12.8 L14,19.2 M18,12.8 L18,19.2' Stroke='White' StrokeThickness='2.2'/>
      <Path x:Name='Check' Visibility='Collapsed' Data='M12.5,16.4 L15.2,19 L19.6,13.4' Stroke='White' StrokeThickness='1.9'/>
    </Canvas>
  </Canvas>
</Window>";
}

public class Bar : Application
{
    const string Hint = "Ask Freefall to do something";
    static readonly AppItem PlanOnly = new AppItem { Name = "Plan only", Title = "Looks at the whole screen and shows the steps. Clicks and types nothing" };
    static readonly AppItem WholeScreen = new AppItem { Name = "Whole screen", Act = true, Title = "Uses your mouse and keyboard in any window. Asks you before each task" };

    Window win;
    TextBox task;
    TextBlock hint, step, target, note, askWhat, askWhy, askSecs, result, about;
    Button go, mic, stop, chip, yes, no, hide;
    FrameworkElement idleRow, runRow, pickPanel, askPanel, resultPanel;
    ListBox apps;
    Forms.NotifyIcon tray;
    readonly DispatcherTimer tick = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(100) };
    AppItem picked = PlanOnly;
    IntPtr hwnd, before; // the bar, and the window you were in before it
    Worker run;
    Drop drop;
    string askId, lastLog = "";
    bool refused; // you said no to a step, which ends the task
    readonly List<string> steps = new List<string>(), said = new List<string>();
    DateTime askSince, askEnds = DateTime.MaxValue, began, killAt = DateTime.MaxValue;
    static int showMe;
    const int NoActivate = 0x08000000; // WS_EX_NOACTIVATE

    bool Running { get { return run != null; } }
    T Get<T>(string name) where T : class { return (T)(object)win.FindName(name); }
    static void Show(UIElement e, bool on) { e.Visibility = on ? Visibility.Visible : Visibility.Collapsed; }

    // Freefall's own clicks can never answer for you, or stop or start a task (EVENT_TAG in safety.rs).
    static bool FromFreefall() { return (uint)Win32.GetMessageExtraInfo().ToInt64() == 0x05C7D1FE; }

    public void Build()
    {
        ShutdownMode = ShutdownMode.OnExplicitShutdown;
        bool dark = false;
        try { dark = Equals(Microsoft.Win32.Registry.GetValue(@"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "AppsUseLightTheme", 1), 0); } catch (Exception) { }
        Action<string, string, string> set = delegate(string key, string night, string day)
        {
            var b = new SolidColorBrush((Color)ColorConverter.ConvertFromString(dark ? night : day)); b.Freeze(); Resources[key] = b;
        };
        set("Bg", "#1D1F26", "#FFFFFF"); set("Line", "#40FFFFFF", "#3315171C"); set("Hover", "#1AF3F4F7", "#1215171C"); set("Pick", "#3A2620", "#FFF3EE");
        set("Text", "#F3F4F7", "#15171C"); set("Muted", "#B4B9C4", "#50555F"); set("Action", "#C93C12", "#C93C12");
        win = (Window)XamlReader.Parse(Xaml);
        task = Get<TextBox>("Task"); hint = Get<TextBlock>("Hint"); step = Get<TextBlock>("Step"); target = Get<TextBlock>("TargetName"); note = Get<TextBlock>("Note"); about = Get<TextBlock>("About");
        askWhat = Get<TextBlock>("AskWhat"); askWhy = Get<TextBlock>("AskWhy"); askSecs = Get<TextBlock>("AskSecs"); result = Get<TextBlock>("Result");
        go = Get<Button>("Go"); mic = Get<Button>("Mic"); stop = Get<Button>("Stop"); chip = Get<Button>("Target"); yes = Get<Button>("Yes"); no = Get<Button>("No"); hide = Get<Button>("Hide");
        idleRow = Get<FrameworkElement>("IdleRow"); runRow = Get<FrameworkElement>("RunRow"); pickPanel = Get<FrameworkElement>("PickPanel"); askPanel = Get<FrameworkElement>("AskPanel"); resultPanel = Get<FrameworkElement>("ResultPanel");
        apps = Get<ListBox>("Apps");
        hint.Text = Hint;

        win.SourceInitialized += delegate
        {
            hwnd = new WindowInteropHelper(win).Handle;
            Win32.RegisterHotKey(hwnd, 1, 0x1 | 0x2 | 0x4000, 0x46); // Ctrl+Alt+F
            HwndSource.FromHwnd(hwnd).AddHook(delegate(IntPtr h, int msg, IntPtr w, IntPtr l, ref bool handled)
            {
                if (msg == showMe || msg == 0x0312) { handled = true; if (msg == 0x0312 && win.IsActive && !Running) HideBar(); else ShowBar(); }
                return IntPtr.Zero;
            });
        };
        win.Closing += delegate(object s, System.ComponentModel.CancelEventArgs e) { e.Cancel = true; if (Running) StopRun(); else HideBar(); };
        win.PreviewKeyDown += Keys;
        Get<FrameworkElement>("Edge").MouseLeftButtonDown += delegate { if (!FromFreefall()) win.DragMove(); };
        task.TextChanged += delegate { Show(hint, task.Text.Length == 0); Show(resultPanel, false); go.IsEnabled = task.Text.Trim().Length > 0; };
        chip.Click += delegate { if (FromFreefall()) return; Show(pickPanel, pickPanel.Visibility != Visibility.Visible); if (pickPanel.Visibility == Visibility.Visible) ListApps(); };
        apps.PreviewMouseLeftButtonUp += delegate { if (!FromFreefall()) Choose(apps.SelectedItem as AppItem); };
        apps.KeyDown += delegate(object s, KeyEventArgs e) { if (e.Key == Key.Enter) { e.Handled = true; Choose(apps.SelectedItem as AppItem); } };
        go.Click += delegate { if (!FromFreefall()) Begin(); };
        // Stop takes the place of Start, so a double click on Start must not stop.
        stop.Click += delegate { if (!FromFreefall() && (DateTime.Now - began).TotalSeconds > 0.6) StopRun(); };
        mic.Click += delegate { if (!FromFreefall()) Speak(); };
        hide.Click += delegate { if (!FromFreefall()) HideBar(); }; // a task goes on, and shows the bar again when it needs you
        yes.Click += delegate { Reply(true); };
        no.Click += delegate { Reply(false); };
        tick.Tick += delegate { Tick(); };
        Choose(PlanOnly);
    }

    void Keys(object s, KeyEventArgs e)
    {
        if (Running) return; // Esc twice is the client's own stop
        if (e.Key == Key.Escape) { e.Handled = true; if (pickPanel.Visibility == Visibility.Visible) Show(pickPanel, false); else HideBar(); }
        else if (e.Key == Key.Enter && task.IsKeyboardFocused && Keyboard.Modifiers != ModifierKeys.Shift) { e.Handled = true; if (go.IsEnabled) Begin(); }
    }

    public void ShowBar()
    {
        IntPtr front = Win32.GetForegroundWindow();
        if (!Running && front != hwnd)
        {
            before = front;
            if (!win.IsVisible) Choose(AppItem.Open().Find(delegate(AppItem a) { return a.Window == front; }) ?? PlanOnly); // the app you are in
        }
        bool first = double.IsNaN(win.Left);
        win.ShowActivated = !Running;
        win.Show();
        if (first) { var a = SystemParameters.WorkArea; win.Left = a.Left + (a.Width - win.Width) / 2; win.Top = a.Top + 8; }
        if (!Running) { win.Activate(); task.Focus(); task.SelectAll(); }
    }

    // Back after it was hidden, without taking the focus from your window.
    void Reveal()
    {
        if (win.IsVisible) return;
        win.ShowActivated = false;
        win.Show();
    }

    void HideBar()
    {
        Show(pickPanel, false); Show(resultPanel, false);
        bool active = win.IsActive;
        win.Hide();
        if (active && before != IntPtr.Zero) Win32.SetForegroundWindow(before);
    }

    void ListApps()
    {
        var open = AppItem.Open();
        open.Insert(0, PlanOnly);
        open.Insert(1, WholeScreen);
        apps.ItemsSource = open;
        apps.SelectedItem = open.Find(delegate(AppItem a) { return a.Exe == picked.Exe && a.Act == picked.Act; });
    }

    void Choose(AppItem a)
    {
        if (a == null) return;
        picked = a;
        target.Text = a.Name;
        note.Text = a.Act ? "uses your mouse and keyboard" : a.Exe == null ? "nothing is clicked" : "sees and uses only this app";
        about.Text = a.Act ? "Freefall sees your main display and works in any window with your mouse and keyboard. It asks before each task and before risky steps. Press Esc twice to stop it." : a.Exe == null ? PlanOnly.Title + "." : "Freefall sees only " + a.Name + ", works in it in the background and asks before risky steps. Your mouse stays yours.";
        Show(pickPanel, false);
        if (win.IsVisible) task.Focus();
    }

    void Speak() // Windows voice typing (Win+H) writes into the task box
    {
        task.Focus();
        foreach (byte k in new byte[] { 0x5B, 0x48 }) Win32.keybd_event(k, 0, 0, UIntPtr.Zero);
        foreach (byte k in new byte[] { 0x48, 0x5B }) Win32.keybd_event(k, 0, 2, UIntPtr.Zero);
    }

    // ---- a task

    void Begin()
    {
        string text = task.Text.Trim();
        if (Running || text.Length == 0) return;
        if (!File.Exists(Worker.Client)) { Finish(false, "The Freefall client is missing: " + Worker.Client); return; }
        steps.Clear(); said.Clear(); lastLog = ""; askId = null; refused = false; killAt = DateTime.MaxValue; began = DateTime.Now;
        step.Text = "Starting"; stop.IsEnabled = true;
        Show(idleRow, false); Show(chip, false); Show(pickPanel, false); Show(resultPanel, false); CloseAsk(); Show(runRow, true);
        Win32.SetWindowDisplayAffinity(hwnd, 0x11); // leave the bar out of screenshots while it works
        // Its buttons then work without taking the focus from the window Freefall types in.
        Win32.SetWindowLong(hwnd, -20, Win32.GetWindowLong(hwnd, -20) | NoActivate);
        IntPtr back = picked.Exe != null ? picked.Window : AppItem.Behind();
        if (back != IntPtr.Zero) Win32.SetForegroundWindow(back);
        var worker = run = new Worker();
        worker.Message += delegate(Dictionary<string, object> m) { if (run == worker) Handle(m); };
        worker.Exited += delegate { if (run == worker) Finish(false, lastLog.Length > 0 ? lastLog : "Freefall ended without saying why."); };
        tick.Start();
        try { worker.Start(text, picked, Dispatcher); }
        catch (Exception e) { Finish(false, "Freefall could not start: " + e.Message); }
    }

    static string Str(Dictionary<string, object> m, string key) { object v; return m.TryGetValue(key, out v) && v != null ? v.ToString() : ""; }

    void Handle(Dictionary<string, object> m)
    {
        string text = Str(m, "text");
        switch (Str(m, "ev"))
        {
            case "log": if (text.Trim().Length > 0) lastLog = text.Trim(); break;
            case "status": if (askId == null) step.Text = text; break;
            case "step":
                steps.Add(text); step.Text = text;
                object x, y;
                if (m.TryGetValue("x", out x) && m.TryGetValue("y", out y)) { if (drop == null) drop = new Drop(); drop.Go(Convert.ToDouble(x), Convert.ToDouble(y)); }
                break;
            case "say": said.Add(text); step.Text = text; break;
            case "ask": Ask(m, text); break;
            case "unask": askId = null; CloseAsk(); break;
            case "end": Finish(Equals(m["ok"], true), text); break;
        }
    }

    void Ask(Dictionary<string, object> m, string text)
    {
        askId = Str(m, "id");
        string kind = Str(m, "kind");
        bool consent = kind == "consent", drive = kind == "drive";
        object seconds;
        askSince = DateTime.Now;
        askEnds = m.TryGetValue("seconds", out seconds) && seconds != null ? askSince.AddSeconds(Math.Max(0, Math.Min(60, Convert.ToDouble(seconds)))) : DateTime.MaxValue;
        askWhat.Text = consent ? "Let Freefall see this and send it?" : drive ? "Let Freefall use your mouse and keyboard?" : text;
        askWhy.Text = consent || drive ? text : "Freefall asks before this step. No answer counts as no.";
        yes.Content = consent || drive ? "Yes, allow" : "Yes, do it";
        no.IsEnabled = true;
        step.Text = "Waiting for you";
        Show(askPanel, true); Show(hide, false); // a question must not wait out of sight
        if (drop != null) drop.Wait(true);
        Reveal();
        Tick();
        System.Media.SystemSounds.Asterisk.Play();
    }

    void CloseAsk() { if (drop != null) drop.Wait(false); Show(askPanel, false); Show(hide, true); }

    void Reply(bool ok)
    {
        if (askId == null || !Running || FromFreefall() || (ok && !yes.IsEnabled)) return;
        run.Answer(askId, ok);
        refused = !ok;
        askId = null;
        CloseAsk();
        step.Text = "Working";
        if (picked.Window != IntPtr.Zero && picked.Exe != null) Win32.SetForegroundWindow(picked.Window);
    }

    void StopRun()
    {
        if (!Running || killAt != DateTime.MaxValue) return;
        stop.IsEnabled = false; step.Text = "Stopping"; askId = null; CloseAsk();
        killAt = DateTime.Now.AddSeconds(4); // it stops by itself; this is for a client that hangs
        run.Stop();
    }

    void Tick()
    {
        // Not at once: a click meant for something else must not land on Yes.
        yes.IsEnabled = askId != null && (DateTime.Now - askSince).TotalSeconds > 0.7;
        askSecs.Text = askId == null || askEnds == DateTime.MaxValue ? "" : Math.Ceiling(Math.Max(0, (askEnds - DateTime.Now).TotalSeconds)) + " s";
        if (Running && DateTime.Now > killAt) Finish(false, "Stopped.");
    }

    void Finish(bool ok, string text)
    {
        tick.Stop();
        if (run != null) { run.Kill(); run = null; }
        if (drop != null) drop.Done(ok);
        askId = null;
        Win32.SetWindowDisplayAffinity(hwnd, 0);
        Win32.SetWindowLong(hwnd, -20, Win32.GetWindowLong(hwnd, -20) & ~NoActivate);
        // What Freefall said, or in a plan the steps it would take.
        var lines = new List<string>();
        if (!ok) lines.Add(refused ? "Stopped: you said no." : text);
        lines.AddRange(said);
        if (picked.Exe == null && !picked.Act && steps.Count > 0) { lines.Add("Steps it would take:"); lines.AddRange(steps.Select(delegate(string s) { return "  " + s; })); }
        if (lines.Count == 0) lines.Add("Done.");
        if (ok) task.Text = ""; // after a failure it stays, to try again
        result.Text = string.Join("\n", lines);
        Show(runRow, false); CloseAsk(); Show(idleRow, true); Show(chip, true); Show(resultPanel, true);
        Reveal();
    }

    void Tray()
    {
        tray = new Forms.NotifyIcon { Text = "Freefall (Ctrl+Alt+F)", Visible = true };
        try { tray.Icon = System.Drawing.Icon.ExtractAssociatedIcon(Process.GetCurrentProcess().MainModule.FileName); } catch (Exception) { tray.Icon = System.Drawing.SystemIcons.Application; }
        tray.MouseClick += delegate(object s, Forms.MouseEventArgs e) { if (e.Button == Forms.MouseButtons.Left) ShowBar(); };
        tray.ContextMenu = new Forms.ContextMenu();
        tray.ContextMenu.MenuItems.Add("Open", delegate { ShowBar(); });
        tray.ContextMenu.MenuItems.Add("Quit", delegate { if (run != null) run.Kill(); tray.Visible = false; Shutdown(); });
    }

    [STAThread]
    static int Main()
    {
        showMe = Win32.RegisterWindowMessage("FreefallBarShow");
        bool first;
        using (new Mutex(true, "FreefallBarWindow", out first))
        {
            if (!first) { Win32.PostMessage(new IntPtr(0xFFFF), showMe, IntPtr.Zero, IntPtr.Zero); return 0; } // every window; only the bar knows it
            var app = new Bar();
            app.Build();
            app.Startup += delegate { app.ShowBar(); app.Tray(); };
            return app.Run();
        }
    }

    const string Panel = "Background='{DynamicResource Bg}' BorderBrush='{DynamicResource Line}' BorderThickness='1'";
    const string Xaml = @"<Window xmlns='http://schemas.microsoft.com/winfx/2006/xaml/presentation' xmlns:x='http://schemas.microsoft.com/winfx/2006/xaml'
  Title='Freefall' Width='420' SizeToContent='Height' WindowStyle='None' ResizeMode='NoResize' AllowsTransparency='True' Background='Transparent' Topmost='True'
  Foreground='{DynamicResource Text}' FontFamily='Segoe UI Variable Text, Segoe UI' FontSize='14' UseLayoutRounding='True'>
  <Window.Resources>
    <Style x:Key='Plain' TargetType='Button'>
      <Setter Property='Foreground' Value='{DynamicResource Text}'/><Setter Property='Background' Value='{DynamicResource Hover}'/><Setter Property='Padding' Value='14,7'/>
      <Setter Property='BorderBrush' Value='Transparent'/><Setter Property='FocusVisualStyle' Value='{x:Null}'/>
      <Setter Property='Template'><Setter.Value><ControlTemplate TargetType='Button'>
        <Border x:Name='b' Background='{TemplateBinding Background}' BorderBrush='{TemplateBinding BorderBrush}' BorderThickness='1.5' CornerRadius='16' Padding='{TemplateBinding Padding}'>
          <ContentPresenter HorizontalAlignment='Center' VerticalAlignment='Center'/></Border>
        <ControlTemplate.Triggers>
          <Trigger Property='IsMouseOver' Value='True'><Setter TargetName='b' Property='Opacity' Value='0.85'/></Trigger>
          <Trigger Property='IsKeyboardFocused' Value='True'><Setter TargetName='b' Property='BorderBrush' Value='{DynamicResource Text}'/></Trigger>
          <Trigger Property='IsEnabled' Value='False'><Setter TargetName='b' Property='Opacity' Value='0.4'/></Trigger>
        </ControlTemplate.Triggers></ControlTemplate></Setter.Value></Setter>
    </Style>
    <Style x:Key='Main' TargetType='Button' BasedOn='{StaticResource Plain}'><Setter Property='Foreground' Value='White'/><Setter Property='Background' Value='{DynamicResource Action}'/></Style>
    <Style TargetType='ListBoxItem'>
      <Setter Property='Template'><Setter.Value><ControlTemplate TargetType='ListBoxItem'>
        <Border x:Name='b' Background='Transparent' CornerRadius='9' Padding='8,5'><ContentPresenter/></Border>
        <ControlTemplate.Triggers>
          <Trigger Property='IsMouseOver' Value='True'><Setter TargetName='b' Property='Background' Value='{DynamicResource Hover}'/></Trigger>
          <Trigger Property='IsSelected' Value='True'><Setter TargetName='b' Property='Background' Value='{DynamicResource Pick}'/></Trigger>
        </ControlTemplate.Triggers></ControlTemplate></Setter.Value></Setter>
    </Style>
  </Window.Resources>
  <StackPanel Margin='10'>
    <Grid>
    <Border x:Name='Edge' CornerRadius='21' Padding='12,4,5,4' " + Panel + @">
      <Border.Effect><DropShadowEffect BlurRadius='12' ShadowDepth='2' Direction='270' Opacity='0.3'/></Border.Effect>
      <DockPanel>
        <Viewbox DockPanel.Dock='Left' Width='20' Height='20' Margin='0,6,6,0' VerticalAlignment='Top' IsHitTestVisible='False'><Canvas Width='64' Height='64'>
          <Path Data='M6,4 L44,15 C55,18 62,28 62,38 C62,52 51,62 38,62 C27,62 18,55 15,45 Z'><Path.Fill><LinearGradientBrush EndPoint='1,1'><GradientStop Color='#FF9A6A' Offset='0'/><GradientStop Color='#FF6A35' Offset='0.55'/><GradientStop Color='#E8532B' Offset='1'/></LinearGradientBrush></Path.Fill></Path>
          <Ellipse Canvas.Left='24' Canvas.Top='21.5' Width='18' Height='11' Fill='#59FFFFFF' RenderTransformOrigin='0.5,0.5'><Ellipse.RenderTransform><RotateTransform Angle='-40'/></Ellipse.RenderTransform></Ellipse></Canvas></Viewbox>
        <Grid>
        <DockPanel x:Name='IdleRow'>
          <Button x:Name='Go' DockPanel.Dock='Right' Style='{StaticResource Main}' IsEnabled='False' AutomationProperties.Name='Start' ToolTip='Start (Enter)' Width='32' Height='32' Padding='0' VerticalAlignment='Bottom'>
            <Path Data='M6,13 L6,1.5 M1,6.5 L6,1.5 L11,6.5' Stroke='White' StrokeThickness='2'/></Button>
          <Button x:Name='Mic' DockPanel.Dock='Right' Style='{StaticResource Plain}' Background='Transparent' AutomationProperties.Name='Speak' ToolTip='Speak instead of typing. Opens Windows voice typing, which may send your voice to Microsoft' Width='32' Height='32' Padding='0' Margin='0,0,3,0' VerticalAlignment='Bottom'>
            <Canvas Width='14' Height='18'><Rectangle Canvas.Left='4' Width='6' Height='11' RadiusX='3' RadiusY='3' Stroke='{DynamicResource Text}' StrokeThickness='1.5'/><Path Data='M1,8 C1,16 13,16 13,8 M7,14 L7,17.5' Stroke='{DynamicResource Text}' StrokeThickness='1.5'/></Canvas></Button>
          <Grid Margin='2,0,6,0'>
            <TextBox x:Name='Task' AutomationProperties.Name='Task' MinHeight='32' MaxHeight='104' TextWrapping='Wrap' VerticalScrollBarVisibility='Auto' VerticalContentAlignment='Center' MaxLength='2000'
              Background='Transparent' BorderThickness='0' Foreground='{DynamicResource Text}' CaretBrush='{DynamicResource Text}'/>
            <TextBlock x:Name='Hint' Foreground='{DynamicResource Muted}' Margin='3,0,0,0' VerticalAlignment='Center' IsHitTestVisible='False'/>
          </Grid>
        </DockPanel>
        <DockPanel x:Name='RunRow' Visibility='Collapsed'>
          <Button x:Name='Stop' DockPanel.Dock='Right' Style='{StaticResource Plain}' AutomationProperties.Name='Stop' ToolTip='Stop (or press Esc twice)' Width='32' Height='32' Padding='0' Focusable='False'>
            <Rectangle Width='11' Height='11' RadiusX='2.5' RadiusY='2.5' Fill='{DynamicResource Text}'/></Button>
          <TextBlock x:Name='Step' Margin='4,0,8,0' VerticalAlignment='Center' TextTrimming='CharacterEllipsis'/>
        </DockPanel>
        </Grid>
      </DockPanel>
    </Border>
    <Button x:Name='Hide' Style='{StaticResource Plain}' Background='{DynamicResource Bg}' BorderBrush='{DynamicResource Line}' Width='20' Height='20' Padding='0' Margin='0,-6,-5,0' HorizontalAlignment='Right' VerticalAlignment='Top' Focusable='False'
      AutomationProperties.Name='Hide' ToolTip='Hide. Ctrl+Alt+F or the icon by the clock brings it back'><Path Data='M0,0 L7,7 M7,0 L0,7' Stroke='{DynamicResource Text}' StrokeThickness='1.5'/></Button>
    </Grid>
    <Button x:Name='Target' Style='{StaticResource Plain}' Background='{DynamicResource Bg}' BorderBrush='{DynamicResource Line}' Padding='11,4' FontSize='12.5' HorizontalAlignment='Center' Margin='0,7,0,0' AutomationProperties.Name='Where Freefall may work'>
      <StackPanel Orientation='Horizontal'><TextBlock x:Name='TargetName' MaxWidth='170' TextTrimming='CharacterEllipsis' FontWeight='SemiBold'/><TextBlock x:Name='Note' Foreground='{DynamicResource Muted}' Margin='6,0,0,0'/>
        <Path Data='M0,0 L3.5,3.5 L7,0' Stroke='{DynamicResource Muted}' StrokeThickness='1.5' Margin='7,2,0,0' VerticalAlignment='Center'/></StackPanel></Button>
    <Border x:Name='PickPanel' Visibility='Collapsed' Margin='0,7,0,0' CornerRadius='14' Padding='4' " + Panel + @"><StackPanel>
      <ListBox x:Name='Apps' AutomationProperties.Name='Apps' MaxHeight='250' Background='Transparent' BorderThickness='0' ScrollViewer.HorizontalScrollBarVisibility='Disabled'>
        <ListBox.ItemTemplate><DataTemplate><StackPanel><TextBlock Text='{Binding Name}' Foreground='{DynamicResource Text}'/><TextBlock Text='{Binding Title}' FontSize='12' TextTrimming='CharacterEllipsis' Foreground='{DynamicResource Muted}'/></StackPanel></DataTemplate></ListBox.ItemTemplate>
      </ListBox>
      <TextBlock x:Name='About' TextWrapping='Wrap' FontSize='12.5' Foreground='{DynamicResource Muted}' Margin='10,7'/></StackPanel></Border>
    <Border x:Name='AskPanel' Visibility='Collapsed' Margin='0,7,0,0' CornerRadius='16' Padding='14,12' " + Panel + @"><StackPanel>
      <ScrollViewer MaxHeight='220' VerticalScrollBarVisibility='Auto'><TextBlock x:Name='AskWhat' TextWrapping='Wrap' FontWeight='SemiBold'/></ScrollViewer>
      <TextBlock x:Name='AskWhy' TextWrapping='Wrap' FontSize='13' Margin='0,4,0,0' Foreground='{DynamicResource Muted}'/>
      <DockPanel Margin='0,12,0,0'>
        <StackPanel DockPanel.Dock='Right' Orientation='Horizontal'><Button x:Name='No' Style='{StaticResource Plain}' Content='No' MinWidth='76' Margin='0,0,8,0' Focusable='False'/><Button x:Name='Yes' Style='{StaticResource Main}' MinWidth='100' Focusable='False'/></StackPanel>
        <TextBlock x:Name='AskSecs' Foreground='{DynamicResource Muted}' VerticalAlignment='Center'/></DockPanel></StackPanel></Border>
    <Border x:Name='ResultPanel' Visibility='Collapsed' Margin='0,7,0,0' CornerRadius='16' Padding='14,9' " + Panel + @">
      <ScrollViewer MaxHeight='260' VerticalScrollBarVisibility='Auto'><TextBlock x:Name='Result' TextWrapping='Wrap'/></ScrollViewer></Border>
  </StackPanel>
</Window>";
}
