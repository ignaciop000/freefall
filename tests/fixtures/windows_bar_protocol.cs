// Console-only tests of the actual pure C# bar policy. Run with /main:BarProtocolTests.
// Never instantiate Bar/Worker or call Win32, never launch WPF.
using System;

static class BarProtocolTests
{
    static void Check(bool condition, string message)
    {
        if (!condition) throw new Exception(message);
    }

    static int Main()
    {
        // The dispatcher may already have queued these when Stop was clicked.
        // Nothing except the end may update the presentation while stopping.
        foreach (string ev in new[] { "log", "status", "step", "say", "ask", "unask", "unknown", "" })
        {
            Check(BarProtocol.CanHandle(false, ev), "ordinary event " + ev);
            Check(!BarProtocol.CanHandle(true, ev), "queued event after Stop: " + ev);
        }
        Check(BarProtocol.CanHandle(false, "end"), "normal terminal event");
        Check(BarProtocol.CanHandle(true, "end"), "Stop must still accept terminal event");

        // Normal, correctly presented approval and rejection are unchanged.
        Check(BarProtocol.CanReply(false, true, "k1", true, true), "enabled approval");
        Check(BarProtocol.CanReply(false, true, "k1", false, false), "rejection is always available");
        Check(!BarProtocol.CanReply(false, true, "k1", true, false), "approval before enabled");
        foreach (string id in new string[] { null, "", "k1" })
        {
            foreach (bool approving in new[] { false, true })
            {
                foreach (bool enabled in new[] { false, true })
                {
                    Check(!BarProtocol.CanReply(true, true, id, approving, enabled), "reply after Stop");
                    Check(!BarProtocol.CanReply(false, false, id, approving, enabled), "reply without running worker");
                    if (String.IsNullOrEmpty(id))
                        Check(!BarProtocol.CanReply(false, true, id, approving, enabled), "reply without question");
                }
            }
        }
        Console.WriteLine("PASS bar Stop event/reply admission");
        return 0;
    }
}
