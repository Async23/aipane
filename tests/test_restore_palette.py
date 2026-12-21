import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from recovery import RestoreExecutor


class RestorePalette(unittest.TestCase):
    def test_detached_startup_gets_both_colours_and_restores_inheritance(self):
        cmd = ["tmux", "-L", f"palette-{os.getpid()}", "-f", "/dev/null"]
        def run(*args):
            return subprocess.check_output([*cmd, *args], text=True).strip()
        pane = run("new-session", "-dP", "-F", "#{pane_id}", "sleep 20")
        self.addCleanup(run, "kill-server")
        executor = RestoreExecutor(dict(os.environ, AIPANE_TMUX=" ".join(cmd)))
        probe = r"""import os,tty,time,select
tty.setraw(0)
os.write(1,b'\033]10;?\007\033]11;?\007')
time.sleep(.15)
print(repr(os.read(0,1024)) if select.select([0],[],[],0)[0] else 'no reply',flush=True)
time.sleep(5)"""
        for theme, bg in [('light','#faf4ed'),('dark','#1f1f28')]:
            run("set", "-g", "@aipane-codex-"+theme, "fg=#575279,bg="+bg)
            with executor.codex_palette(pane, theme):
                run("respawn-pane","-k","-t",pane,sys.executable,"-c",probe)
                for _ in range(40):
                    screen = run("capture-pane","-p","-t",pane)
                    if "rgb:" in screen:
                        break
                    time.sleep(.03)
                self.assertIn("10;rgb:5757/5252/7979", screen)
                self.assertIn("11;rgb:"+bg[1:3]*2, screen)
            self.assertEqual(run("show","-pv","-t",pane,"window-style"), "")
            self.assertEqual(run("show","-pv","-t",pane,"window-active-style"), "")
        run("set","-p","-t",pane,"window-style","bg=red")
        with executor.codex_palette(pane, "light"):
            self.assertEqual(run("show","-pv","-t",pane,"window-style"), "bg=red")
