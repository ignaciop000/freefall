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
[assembly: System.Reflection.AssemblyVersion("0.3.1.0")]

static class Win32
{
    public delegate bool EnumProc(IntPtr h, IntPtr l);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc p, IntPtr l);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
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
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
    public static double Scale(Visual v) { var s = PresentationSource.FromVisual(v); return s == null || s.CompositionTarget == null ? 1 : s.CompositionTarget.TransformToDevice.M11; }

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

static class Desktop
{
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

    // The task goes through stdin.
    public const string Arguments = "--ui --seconds 600 --mode drive";

    public void Start(string task, List<Dictionary<string, object>> earlier, Dispatcher ui)
    {
        p.StartInfo = new ProcessStartInfo(Client, Arguments) {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8 };
        p.Start();
        // It waits for its task, so nothing has started that the job would miss.
        if (!Win32.AssignProcessToJobObject(job, p.Handle)) { p.Kill(); throw new System.ComponentModel.Win32Exception(); }
        Send(new Dictionary<string, object> { { "task", task }, { "at", DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", System.Globalization.CultureInfo.InvariantCulture) }, { "earlier", earlier } });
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

// Pure admission rules for the bar's own presentation. The worker still
// owns every input, consent and safety rule. Once Stop is requested, only
// the terminal event may update the bar; a queued question cannot reopen it.
static class BarProtocol
{
    public static bool CanHandle(bool stopping, string kind) { return !stopping || kind == "end"; }

    public static bool CanReply(bool stopping, bool running, string id, bool approving, bool yesEnabled)
    {
        return !stopping && running && !string.IsNullOrEmpty(id) && (!approving || yesEnabled);
    }
}

public class Bar : Application
{
    const string Hint = "Ask Freefall to do something", ReplyHint = "Reply to Freefall";

    Window win;
    TextBox task;
    TextBlock hint, step, askWhat, askWhy, askSecs, result;
    Button go, mic, stop, yes, no, hide, fresh;
    FrameworkElement idleRow, runRow, askPanel, resultPanel;
    Forms.NotifyIcon tray;
    readonly DispatcherTimer tick = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(100) };
    IntPtr hwnd, before; // the bar, and the window you were in before it
    Worker run;
    Drop drop;
    string askId, lastLog = "";
    bool refused; // you said no to the screen or the mouse, which ends the task
    bool askStep; // the question is about one step: the task is paused, and a no goes on without it
    readonly List<string> said = new List<string>();
    // What you asked and how it ended, so that you can answer a question. Only
    // in memory, for half an hour; every task gets a client and a brain of its own.
    class Earlier { public string Request, Result, Outcome; public DateTime At; }
    readonly List<Earlier> earlier = new List<Earlier>();
    string asked; // the running task
    bool question; // it ended with a question to you
    Point? home; // where you had the bar before it made room for a click
    DateTime askSince, askEnds = DateTime.MaxValue, began, killAt = DateTime.MaxValue;
    static int showMe, makeRoom;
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
        set("Bg", "#1D1F26", "#FFFFFF"); set("Line", "#40FFFFFF", "#3315171C"); set("Hover", "#1AF3F4F7", "#1215171C");
        set("Text", "#F3F4F7", "#15171C"); set("Muted", "#B4B9C4", "#50555F"); set("Action", "#C93C12", "#C93C12");
        win = (Window)XamlReader.Parse(Xaml);
        task = Get<TextBox>("Task"); hint = Get<TextBlock>("Hint"); step = Get<TextBlock>("Step");
        askWhat = Get<TextBlock>("AskWhat"); askWhy = Get<TextBlock>("AskWhy"); askSecs = Get<TextBlock>("AskSecs"); result = Get<TextBlock>("Result");
        go = Get<Button>("Go"); mic = Get<Button>("Mic"); stop = Get<Button>("Stop"); yes = Get<Button>("Yes"); no = Get<Button>("No"); hide = Get<Button>("Hide"); fresh = Get<Button>("Fresh");
        idleRow = Get<FrameworkElement>("IdleRow"); runRow = Get<FrameworkElement>("RunRow"); askPanel = Get<FrameworkElement>("AskPanel"); resultPanel = Get<FrameworkElement>("ResultPanel");
        hint.Text = Hint;

        win.SourceInitialized += delegate
        {
            hwnd = new WindowInteropHelper(win).Handle;
            Win32.RegisterHotKey(hwnd, 1, 0x1 | 0x2 | 0x4000, 0x46); // Ctrl+Alt+F
            HwndSource.FromHwnd(hwnd).AddHook(delegate(IntPtr h, int msg, IntPtr w, IntPtr l, ref bool handled)
            {
                if (msg == makeRoom && makeRoom != 0) { handled = true; MakeRoom(w.ToInt64(), l.ToInt64()); }
                else if (msg == showMe || msg == 0x0312) { handled = true; if (msg == 0x0312 && win.IsActive && !Running) HideBar(); else ShowBar(); }
                return IntPtr.Zero;
            });
        };
        win.Closing += delegate(object s, System.ComponentModel.CancelEventArgs e) { e.Cancel = true; if (Running) StopRun(); else HideBar(); };
        win.PreviewKeyDown += Keys;
        Get<FrameworkElement>("Edge").MouseLeftButtonDown += delegate { if (!FromFreefall()) { home = null; win.DragMove(); } };
        win.SizeChanged += delegate { KeepOnScreen(); };
        task.TextChanged += delegate { Show(hint, task.Text.Length == 0); if (!question) Show(resultPanel, false); go.IsEnabled = task.Text.Trim().Length > 0; };
        go.Click += delegate { if (!FromFreefall()) Begin(); };
        // Stop takes the place of Start, so a double click on Start must not stop.
        stop.Click += delegate { if (!FromFreefall() && (DateTime.Now - began).TotalSeconds > 0.6) StopRun(); };
        mic.Click += delegate { if (!FromFreefall()) Speak(); };
        hide.Click += delegate { if (!FromFreefall()) HideBar(); }; // a task goes on, and shows the bar again when it needs you
        fresh.Click += delegate { if (!FromFreefall()) StartOver(); };
        yes.Click += delegate { Reply(true); };
        no.Click += delegate { Reply(false); };
        tick.Tick += delegate { Tick(); };
    }

    void Keys(object s, KeyEventArgs e)
    {
        if (Running) return; // Esc twice is the client's own stop
        if (e.Key == Key.Escape) { e.Handled = true; HideBar(); }
        else if (e.Key == Key.Enter && task.IsKeyboardFocused && Keyboard.Modifiers != ModifierKeys.Shift) { e.Handled = true; if (go.IsEnabled) Begin(); }
    }

    public void ShowBar()
    {
        IntPtr front = Win32.GetForegroundWindow();
        if (!Running && front != hwnd) before = front;
        bool first = double.IsNaN(win.Left);
        win.ShowActivated = !Running;
        win.Show();
        if (first) { var a = SystemParameters.WorkArea; win.Left = a.Left + (a.Width - win.Width) / 2; win.Top = a.Top + 8; }
        if (!Running) { win.Activate(); task.Focus(); task.SelectAll(); }
    }

    // Freefall is about to click where the bar is. The planner cannot see the
    // bar, so it would only find that the click does nothing. x and y in pixels.
    void MakeRoom(double x, double y)
    {
        if (!Running || !win.IsVisible) return;
        double scale = Win32.Scale(win);
        var point = new Point(x / scale, y / scale);
        if (!new Rect(win.Left, win.Top, win.ActualWidth, win.ActualHeight).Contains(point)) return;
        var a = SystemParameters.WorkArea;
        foreach (double top in new[] { a.Bottom - win.ActualHeight - 8, a.Top + 8 })
        {
            if (new Rect(win.Left, top, win.ActualWidth, win.ActualHeight).Contains(point)) continue;
            if (home == null) home = new Point(win.Left, win.Top);
            win.Top = top;
            return;
        }
    }

    // A question or a long answer opens downwards.
    void KeepOnScreen()
    {
        var a = SystemParameters.WorkArea;
        if (home != null && win.Top + win.ActualHeight > a.Bottom) win.Top = Math.Max(a.Top, a.Bottom - win.ActualHeight);
    }

    void StartOver()
    {
        earlier.Clear(); question = false;
        hint.Text = Hint; task.Text = "";
        Show(resultPanel, false);
        task.Focus();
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
        Show(resultPanel, false);
        bool active = win.IsActive;
        win.Hide();
        if (active && before != IntPtr.Zero) Win32.SetForegroundWindow(before);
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
        earlier.RemoveAll(delegate(Earlier t) { return DateTime.Now - t.At > TimeSpan.FromMinutes(30); });
        var before = new List<Dictionary<string, object>>();
        foreach (var t in earlier)
        {
            var row = new Dictionary<string, object> { { "request", t.Request }, { "result", t.Result } };
            if (t.Outcome != null) row["outcome"] = t.Outcome;
            before.Add(row);
        }
        asked = text; question = false;
        said.Clear(); lastLog = ""; askId = null; refused = false; killAt = DateTime.MaxValue; began = DateTime.Now;
        step.Text = "Starting"; stop.IsEnabled = true;
        Show(idleRow, false); Show(resultPanel, false); CloseAsk(); Show(runRow, true);
        Win32.SetWindowDisplayAffinity(hwnd, 0x11); // leave the bar out of screenshots while it works
        // Its buttons then work without taking the focus from the window Freefall types in.
        Win32.SetWindowLong(hwnd, -20, Win32.GetWindowLong(hwnd, -20) | NoActivate);
        IntPtr back = Desktop.Behind();
        if (back != IntPtr.Zero) Win32.SetForegroundWindow(back);
        var worker = run = new Worker();
        worker.Message += delegate(Dictionary<string, object> m) { if (run == worker) Handle(m); };
        worker.Exited += delegate { if (run == worker) Finish(false, lastLog.Length > 0 ? lastLog : "Freefall ended without saying why."); };
        tick.Start();
        try { worker.Start(text, before, Dispatcher); }
        catch (Exception e) { Finish(false, "Freefall could not start: " + e.Message); }
    }

    static string Str(Dictionary<string, object> m, string key) { object v; return m.TryGetValue(key, out v) && v != null ? v.ToString() : ""; }

    void Handle(Dictionary<string, object> m)
    {
        string ev = Str(m, "ev");
        if (!BarProtocol.CanHandle(killAt != DateTime.MaxValue, ev)) return;
        string text = Str(m, "text");
        switch (ev)
        {
            case "log": if (text.Trim().Length > 0) lastLog = text.Trim(); break;
            case "status": if (askId == null) step.Text = text; break;
            case "step":
                step.Text = text;
                object x, y;
                if (m.TryGetValue("x", out x) && m.TryGetValue("y", out y)) { if (drop == null) drop = new Drop(); drop.Go(Convert.ToDouble(x), Convert.ToDouble(y)); }
                break;
            case "say": said.Add(text); step.Text = text; break;
            case "ask": Ask(m, text); break;
            case "unask": askId = null; CloseAsk(); break;
            case "end": Finish(Equals(m["ok"], true), text, Str(m, "outcome")); break;
        }
    }

    void Ask(Dictionary<string, object> m, string text)
    {
        askId = Str(m, "id");
        string kind = Str(m, "kind");
        bool consent = kind == "consent", drive = kind == "drive";
        object seconds;
        askSince = DateTime.Now;
        askEnds = m.TryGetValue("seconds", out seconds) && seconds != null ? askSince.AddSeconds(Math.Max(0, Math.Min(3600, Convert.ToDouble(seconds)))) : DateTime.MaxValue;
        askWhat.Text = consent ? "Let Freefall see this and send it?" : drive ? "Let Freefall use your mouse and keyboard?" : text;
        askWhy.Text = consent || drive ? text : "Paused until you answer. Reject goes on without this step.";
        askStep = !consent && !drive;
        yes.Content = askStep ? "Approve" : "Yes, allow"; no.Content = askStep ? "Reject" : "No";
        no.IsEnabled = true;
        step.Text = askStep ? "Paused" : "Waiting for you";
        Show(askPanel, true); Show(hide, false); // a question must not wait out of sight
        if (drop != null) drop.Wait(true);
        Reveal();
        Tick();
        System.Media.SystemSounds.Asterisk.Play();
    }

    void CloseAsk() { if (drop != null) drop.Wait(false); Show(askPanel, false); Show(hide, true); }

    void Reply(bool ok)
    {
        if (!BarProtocol.CanReply(killAt != DateTime.MaxValue, Running, askId, ok, yes.IsEnabled) || FromFreefall()) return;
        run.Answer(askId, ok);
        refused = !ok && !askStep;
        askId = null;
        CloseAsk();
        step.Text = "Working";
    }

    void StopRun()
    {
        if (!Running || killAt != DateTime.MaxValue) return;
        // Fence queued worker messages before changing the presentation.
        // The worker stops by itself; this deadline is for one that hangs.
        killAt = DateTime.Now.AddSeconds(4);
        stop.IsEnabled = false; step.Text = "Stopping"; askId = null; CloseAsk();
        run.Stop();
    }

    void Tick()
    {
        // Not at once: a click meant for something else must not land on Yes.
        yes.IsEnabled = killAt == DateTime.MaxValue && !string.IsNullOrEmpty(askId) && (DateTime.Now - askSince).TotalSeconds > 0.7;
        double left = askId == null || askEnds == DateTime.MaxValue ? 61 : (askEnds - DateTime.Now).TotalSeconds;
        askSecs.Text = left > 60 ? "" : Math.Ceiling(Math.Max(0, left)) + " s"; // half an hour in all: only the end is worth a count
        if (Running && DateTime.Now > killAt) Finish(false, "Stopped.");
    }

    void Finish(bool ok, string text, string outcome = null)
    {
        bool ran = run != null;
        // Stop wins against a terminal message already queued to the UI.
        if (killAt != DateTime.MaxValue && ran) { ok = false; text = "Stopped."; outcome = "stopped"; }
        outcome = !ok ? (outcome == "stopped" ? outcome : null) : (outcome == "needs_input" || outcome == "completed" ? outcome : null);
        tick.Stop();
        if (run != null) { run.Kill(); run = null; }
        if (drop != null) drop.Done(ok);
        askId = null;
        Win32.SetWindowDisplayAffinity(hwnd, 0);
        Win32.SetWindowLong(hwnd, -20, Win32.GetWindowLong(hwnd, -20) & ~NoActivate);
        // What Freefall said.
        var lines = new List<string>();
        if (!ok) lines.Add(refused ? "Stopped: you said no." : text);
        lines.AddRange(said);
        if (lines.Count == 0) lines.Add("Done.");
        if (home != null) { win.Left = home.Value.X; win.Top = home.Value.Y; home = null; }
        if (ran)
        {
            string all = string.Join(" ", lines);
            earlier.Add(new Earlier { Request = asked, Result = all.Length > 600 ? all.Substring(0, 600) : all, Outcome = outcome, At = DateTime.Now });
            if (earlier.Count > 6) earlier.RemoveAt(0);
            question = ok && outcome == "needs_input";
        }
        hint.Text = question ? ReplyHint : Hint;
        Show(fresh, earlier.Count > 0);
        if (ok) task.Text = ""; // after a failure it stays, to try again
        result.Text = string.Join("\n", lines);
        Show(runRow, false); CloseAsk(); Show(idleRow, true); Show(resultPanel, true);
        Reveal();
    }

    void Tray()
    {
        tray = new Forms.NotifyIcon { Text = "Freefall (Ctrl+Alt+F)", Visible = true };
        try { tray.Icon = System.Drawing.Icon.ExtractAssociatedIcon(Process.GetCurrentProcess().MainModule.FileName); } catch (Exception) { tray.Icon = System.Drawing.SystemIcons.Application; }
        tray.MouseClick += delegate(object s, Forms.MouseEventArgs e) { if (e.Button == Forms.MouseButtons.Left) ShowBar(); };
        tray.ContextMenu = new Forms.ContextMenu();
        tray.ContextMenu.MenuItems.Add("Open", delegate { ShowBar(); });
        tray.ContextMenu.MenuItems.Add("Task records", delegate { OpenRecords(); });
        tray.ContextMenu.MenuItems.Add("Task log (bitacora.md)", delegate { OpenRecords("bitacora.md"); });
        tray.ContextMenu.MenuItems.Add("Quit", delegate { if (run != null) run.Kill(); tray.Visible = false; Shutdown(); });
    }

    // One file per task, written by the client (core/src/record.rs).
    static void OpenRecords(string file = null)
    {
        string dir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".freefall", "bar-tasks");
        try { Directory.CreateDirectory(dir); if (file != null && File.Exists(Path.Combine(dir, file))) Process.Start("notepad.exe", "\"" + Path.Combine(dir, file) + "\""); else Process.Start("explorer.exe", "\"" + dir + "\""); } catch (Exception) { }
    }

    [STAThread]
    static int Main()
    {
        showMe = Win32.RegisterWindowMessage("FreefallBarShow");
        makeRoom = Win32.RegisterWindowMessage("FreefallBarMakeRoom"); // win/probe.rs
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
    <Border x:Name='AskPanel' Visibility='Collapsed' Margin='0,7,0,0' CornerRadius='16' Padding='14,12' " + Panel + @"><StackPanel>
      <ScrollViewer MaxHeight='220' VerticalScrollBarVisibility='Auto'><TextBlock x:Name='AskWhat' TextWrapping='Wrap' FontWeight='SemiBold'/></ScrollViewer>
      <TextBlock x:Name='AskWhy' TextWrapping='Wrap' FontSize='13' Margin='0,4,0,0' Foreground='{DynamicResource Muted}'/>
      <DockPanel Margin='0,12,0,0'>
        <StackPanel DockPanel.Dock='Right' Orientation='Horizontal'><Button x:Name='No' Style='{StaticResource Plain}' Content='No' MinWidth='76' Margin='0,0,8,0' Focusable='False'/><Button x:Name='Yes' Style='{StaticResource Main}' MinWidth='100' Focusable='False'/></StackPanel>
        <TextBlock x:Name='AskSecs' Foreground='{DynamicResource Muted}' VerticalAlignment='Center'/></DockPanel></StackPanel></Border>
    <Border x:Name='ResultPanel' Visibility='Collapsed' Margin='0,7,0,0' CornerRadius='16' Padding='14,9' " + Panel + @">
      <StackPanel><ScrollViewer MaxHeight='260' VerticalScrollBarVisibility='Auto'><TextBlock x:Name='Result' TextWrapping='Wrap'/></ScrollViewer>
      <Button x:Name='Fresh' Style='{StaticResource Plain}' Content='Start over' FontSize='12' Padding='10,3' Margin='0,8,0,0' HorizontalAlignment='Right' ToolTip='Forget what was asked before'/></StackPanel></Border>
  </StackPanel>
</Window>";
}
