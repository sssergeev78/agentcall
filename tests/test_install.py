"""The installer and the doctor, offline: a throwaway home, no downloads, no service, no secrets printed."""
import contextlib
import importlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

APT_SIMULATION = """NOTE: This is only a simulation!
Reading package lists...
The following NEW packages will be installed:
  asterisk asterisk-config libsrtp2-1
Inst libsrtp2-1 (2.5.0-3build1 Ubuntu:24.04/noble [amd64])
Inst libssl3t64 [3.0.13-0ubuntu3.1] (3.0.13-0ubuntu3.4 Ubuntu:24.04/noble-updates [amd64])
Inst asterisk-config (1:20.6.0~dfsg+~cs6.13.40431414-2build5 Ubuntu:24.04/noble [all])
Inst asterisk:amd64 (1:20.6.0~dfsg+~cs6.13.40431414-2build5 Ubuntu:24.04/noble [amd64])
Conf libsrtp2-1 (2.5.0-3build1 Ubuntu:24.04/noble [amd64])
"""


class Home:
    """A fresh $HOME with XDG dirs; the agentcall modules are reloaded so their paths follow it."""
    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        h = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"HOME": str(h), "XDG_CONFIG_HOME": str(h / ".config"),
                                                "XDG_DATA_HOME": str(h / ".local/share"),
                                                "XDG_STATE_HOME": str(h / ".local/state"),
                                                "CODEX_HOME": str(h / ".codex"), "LANG": "ru_RU.UTF-8"})
        self.env.start()
        import agentcall.journal, agentcall.service, agentcall.doctor, agentcall.installer
        with mock.patch("pathlib.Path.home", return_value=h):
            for m in (agentcall.journal, agentcall.service, agentcall.doctor, agentcall.installer):
                importlib.reload(m)
        self.home = h
        return self

    def __exit__(self, *exc):
        self.env.stop()
        import agentcall.journal, agentcall.service, agentcall.doctor, agentcall.installer
        for m in (agentcall.journal, agentcall.service, agentcall.doctor, agentcall.installer):
            importlib.reload(m)
        self.tmp.cleanup()


class Packages(unittest.TestCase):
    def test_parse_simulation(self):
        """New packages only: an upgrade of something installed ('[old]') is left to the system."""
        from agentcall import installer
        self.assertEqual(installer.parse_simulation(APT_SIMULATION), ["asterisk", "asterisk-config", "libsrtp2-1"])

    def test_render_refuses_leftovers(self):
        from agentcall import installer
        self.assertEqual(installer.render("a {{X}} b", {"X": "1"}), "a 1 b")
        with self.assertRaises(ValueError):
            installer.render("a {{X}} {{Y}}", {"X": "1"})

    def test_templates_render(self):
        """Every placeholder in the shipped templates has a value."""
        from agentcall import installer, service
        cfg = json.loads(json.dumps(service.DEFAULTS))
        cfg["rules"]["timezone"] = "Europe/Helsinki"
        values = installer.skill_values(cfg)
        templates = [f for f in (installer.CHECKOUT / "skills/call-owner").rglob("*") if f.is_file()]
        templates += [installer.CHECKOUT / "systemd/agentcall.service", installer.CHECKOUT / "codex/agentcall.rules"]
        for f in templates:
            self.assertNotIn("/home/", f.read_text(), f)                 # no one's home directory in a template
            if "skills" in f.parts:
                installer.render(f.read_text(), values)
        skill = installer.render((installer.CHECKOUT / "skills/call-owner/SKILL.md").read_text(), values)
        self.assertIn(f"{installer.AGENT_CALL} call --initiative", skill)
        self.assertIn("quiet hours 22:00–08:00", skill)
        self.assertIn("(Europe/Helsinki)", skill)
        unit = installer.unit_text()
        self.assertIn(f"WorkingDirectory={installer.CHECKOUT}", unit)
        rules = installer.render((installer.CHECKOUT / "codex/agentcall.rules").read_text(), {"AGENT_CALL": "/x/agent-call"})
        self.assertIn('pattern = ["/x/agent-call", ["call", "status", "end"]]', rules)


class Install(unittest.TestCase):
    def test_fresh_home_then_rerun_keeps_files(self):
        with Home() as h:
            from agentcall import installer
            root = h.home / "unpacked"
            fake_unpack = mock.patch.object(installer, "unpack", side_effect=lambda pkgs, r, marker, force=False: root)
            no_system = mock.patch.object(installer, "system_asterisk_ok", return_value=False)
            with fake_unpack as up, no_system, mock.patch("shutil.which", side_effect=lambda n: "/usr/bin/apt-get" if n == "apt-get" else None), \
                    mock.patch.object(installer, "systemctl", return_value=False), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                rc = installer.main(["--dot-url", "https://chatgpt.com/dots/abc"])
            self.assertEqual(rc, 2)                                   # trunk not filled in yet
            self.assertEqual({c.args[2] for c in up.call_args_list}, {"asterisk", "xvfb"})
            cfg = json.loads((h.home / ".config/agentcall/config.json").read_text())
            self.assertEqual(cfg["dot_url"], "https://chatgpt.com/dots/abc")
            self.assertEqual(cfg["ui_language"], "ru_RU")
            self.assertEqual(cfg["asterisk_root"], str(root))
            self.assertTrue(cfg["rules"]["timezone"])
            trunk = h.home / ".config/agentcall/trunk.json"
            self.assertEqual(trunk.stat().st_mode & 0o777, 0o600)
            self.assertIn("trunk filled in", out.getvalue())
            self.assertFalse((h.home / ".codex").exists())            # no ChatGPT/Codex home: no skill written

            # The owner fills the trunk file and edits the config; a second run keeps both.
            trunk.write_text(json.dumps({"login": "123456-103", "password": "s3cret-not-printed", "peer_extension": "100"}))
            cfg["max_minutes"] = 7
            (h.home / ".config/agentcall/config.json").write_text(json.dumps(cfg))
            (h.home / ".codex").mkdir()
            with fake_unpack, no_system, mock.patch.object(installer, "systemctl", return_value=False), \
                    contextlib.redirect_stdout(io.StringIO()) as out2:
                installer.main([])
            self.assertEqual(json.loads((h.home / ".config/agentcall/config.json").read_text())["max_minutes"], 7)
            self.assertIn("s3cret-not-printed", trunk.read_text())
            self.assertNotIn("s3cret-not-printed", out2.getvalue())
            self.assertTrue((h.home / ".codex/skills/call-owner/SKILL.md").exists())
            self.assertTrue((h.home / ".config/systemd/user/agentcall.service").exists())


class Doctor(unittest.TestCase):
    def test_trunk_checks_never_print_secrets(self):
        with Home() as h:
            from agentcall import doctor, service
            cfg = service.load_config()
            trunk = Path(cfg["credentials"])
            trunk.parent.mkdir(parents=True)
            trunk.write_text(json.dumps({"login": "123456-103", "password": "pw-never-shown", "peer_extension": "100",
                                         "transport": "udp", "media_encryption": "no"}))
            os.chmod(trunk, 0o644)
            rep = doctor.run(cfg, with_service=False)
            text = json.dumps(rep)
            self.assertNotIn("pw-never-shown", text)
            self.assertNotIn("123456-103", text)
            by = {c["check"]: c for c in rep["checks"]}
            self.assertFalse(by["trunk file private"]["ok"])
            self.assertTrue(by["trunk filled in"]["ok"])
            self.assertIn("udp", by["trunk settings"]["detail"])
            self.assertNotIn("CA bundle", by)                          # no TLS: no CA bundle needed

    def test_placeholder_and_bad_transport(self):
        with Home():
            from agentcall import doctor, service
            cfg = service.load_config()
            trunk = Path(cfg["credentials"])
            trunk.parent.mkdir(parents=True)
            trunk.write_text(json.dumps({"login": "CHANGE_ME", "password": "CHANGE_ME", "peer_extension": "100"}))
            os.chmod(trunk, 0o600)
            by = {c["check"]: c for c in doctor.run(cfg, with_service=False)["checks"]}
            self.assertFalse(by["trunk filled in"]["ok"])
            trunk.write_text(json.dumps({"login": "a", "password": "b", "peer_extension": "100", "transport": "ws"}))
            by = {c["check"]: c for c in doctor.run(cfg, with_service=False)["checks"]}
            self.assertFalse(by["trunk settings"]["ok"])


class InstallEdges(unittest.TestCase):
    def run_installer(self, h, argv=(), which=None):
        from agentcall import installer
        root = h.home / "unpacked"
        patches = [mock.patch.object(installer, "unpack", side_effect=lambda pkgs, r, marker, force=False: root),
                   mock.patch.object(installer, "system_asterisk_ok", return_value=False)]
        if which:
            patches.append(mock.patch("shutil.which", side_effect=which))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            rc = installer.main(list(argv))
        return rc, out.getvalue()

    def test_unit_symlinked_into_checkout_is_replaced_not_written_through(self):
        """An older install linked the unit into the checkout; writing through it would overwrite the template."""
        with Home() as h:
            from agentcall import installer
            template = h.home / "checkout-template.service"
            template.write_text((installer.CHECKOUT / "systemd/agentcall.service").read_text())
            unit = h.home / ".config/systemd/user/agentcall.service"
            unit.parent.mkdir(parents=True)
            unit.symlink_to(template)
            with mock.patch.object(installer, "systemctl", return_value=False):
                self.run_installer(h, ["--no-service"])
            self.assertFalse(unit.is_symlink())
            self.assertIn(f"WorkingDirectory={installer.CHECKOUT}", unit.read_text())
            self.assertIn("{{CHECKOUT}}", template.read_text())         # the template itself untouched

    def test_optional_login_timer_not_enabled_by_default(self):
        with Home() as h:
            from agentcall import installer
            with mock.patch.object(installer, "systemctl", return_value=True) as ctl:
                self.run_installer(h)
            self.assertFalse((h.home / ".config/systemd/user/agentcall-login.timer").exists())
            self.assertNotIn(mock.call("enable", "agentcall-login.timer"), ctl.call_args_list)

    def test_optional_login_timer_enabled_for_next_graphical_session(self):
        with Home() as h:
            from agentcall import installer
            with mock.patch.object(installer, "systemctl", return_value=True) as ctl:
                self.run_installer(h, ["--autostart-login"])
            directory = h.home / ".config/systemd/user"
            timer = (directory / "agentcall-login.timer").read_text()
            unit = (directory / "agentcall-login.service").read_text()
            self.assertIn("OnActiveSec=150s", timer)
            self.assertIn("WantedBy=graphical-session.target", timer)
            self.assertIn("-m agentcall login-if-needed", unit)
            self.assertNotIn("{{", unit)
            self.assertIn(mock.call("enable", "agentcall-login.timer"), ctl.call_args_list)
            self.assertNotIn(mock.call("enable", "--now", "agentcall-login.timer"), ctl.call_args_list)

    def test_no_service_does_not_enable_login_timer(self):
        with Home() as h:
            from agentcall import installer
            with mock.patch.object(installer, "systemctl", return_value=True) as ctl:
                self.run_installer(h, ["--autostart-login", "--no-service"])
            self.assertNotIn(mock.call("enable", "agentcall-login.timer"), ctl.call_args_list)

    def test_no_systemctl_no_crash(self):
        with Home() as h:
            rc, out = self.run_installer(h, ["--no-service"],
                                         which=lambda n: "/usr/bin/apt-get" if n == "apt-get" else None)
            self.assertEqual(rc, 2)
            self.assertIn("scripts/agent-call serve", out)

    def test_check_exit_code(self):
        with Home() as h:
            from agentcall import installer
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(installer.main(["--check"]), 1)        # no trunk file: an error, exit 1

    def test_system_flag_corrects_existing_paths_only(self):
        with Home() as h:
            from agentcall import installer
            cfg_path = h.home / ".config/agentcall/config.json"
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text(json.dumps({"asterisk_root": "/nowhere", "xvfb": "/nowhere/Xvfb", "max_minutes": 9}))
            with mock.patch.object(installer, "system_install"), mock.patch.object(installer, "systemctl", return_value=False):
                self.run_installer(h, ["--system", "--no-service"])
            cfg = json.loads(cfg_path.read_text())
            self.assertEqual(cfg["asterisk_root"], "/")
            self.assertEqual(cfg["max_minutes"], 9)


class TrunkAndConfig(unittest.TestCase):
    def load(self, d):
        from agentcall import service
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write(json.dumps(d))
        self.addCleanup(os.unlink, f.name)
        return service.load_trunk(f.name)

    def test_port_follows_transport(self):
        base = {"login": "a", "password": "b", "peer_extension": "100"}
        self.assertEqual(self.load(base).port, 5061)
        self.assertEqual(self.load({**base, "transport": "udp"}).port, 5060)
        self.assertEqual(self.load({**base, "transport": "udp", "port": 5080}).port, 5080)

    def test_older_trunk_files_still_load(self):
        """The deployed trunk file (2026-11) says srtp-mand and carries keys this code does not use."""
        t = self.load({"login": "a", "password": "b", "peer_extension": "100", "server": "pbx.zadarma.com",
                       "port": 5061, "transport": "tls", "media_encryption": "srtp-mand", "verify_tls": True,
                       "peer_login": "x", "recording": False, "forwarding": False, "external_calls_enabled": False})
        self.assertEqual((t.transport, t.media_encryption, t.port), ("tls", "sdes", 5061))
        self.assertEqual(self.load({"login": "a", "password": "b", "peer_extension": "1", "media_encryption": "none"}).media_encryption, "no")

    def test_several_owner_extensions(self):
        t = self.load({"login": "a", "password": "b", "peer_extension": ["100", 101]})
        self.assertEqual(t.peers(), ("100", "101"))
        self.assertEqual(self.load({"login": "a", "password": "b", "peer_extension": 100}).peers(), ("100",))

    def test_bad_values_are_clear_errors(self):
        base = {"login": "a", "password": "b", "peer_extension": "100"}
        for bad in ([1, 2], {**base, "login": None}, {**base, "networks": "198.51.100.0/24"},
                    {**base, "networks": ["not-a-net"]}, {**base, "port": "x"}, {**base, "transport": "ws"},
                    {**base, "media_encryption": "dtls"}, {**base, "peer_extension": []},
                    {**base, "peer_extension": ["100", "1 0 1"]}, {**base, "peer_extension": None}):
            with self.assertRaises(ValueError, msg=bad):
                self.load(bad)

    def test_chrome_locale_accepts_chatgpt_tags(self):
        from agentcall.dot import chrome_locale
        self.assertEqual(chrome_locale("pt-BR"), ("pt_BR:pt", "pt_BR.UTF-8"))
        self.assertEqual(chrome_locale("ru"), ("ru_RU:ru", "ru_RU.UTF-8"))
        self.assertEqual(chrome_locale("en"), ("en_US:en", "en_US.UTF-8"))

    def test_libdir_other_layouts(self):
        from agentcall import asterisk
        for layout in ("usr/lib64", "usr/lib"):
            with tempfile.TemporaryDirectory() as d:
                root = Path(d)
                (root / layout / "asterisk/modules").mkdir(parents=True)
                self.assertEqual(asterisk.libdir(root), root / layout)


class Display(unittest.TestCase):
    def test_unpacked_xvfb_gets_its_libraries(self):
        from agentcall import xvfb
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "usr/lib/x86_64-linux-gnu").mkdir(parents=True)
            (root / "usr/share/X11/xkb").mkdir(parents=True)
            with mock.patch.object(xvfb, "SYSTEM_XKB", root / "absent"):
                argv, env = xvfb.command(str(root / "usr/bin/Xvfb"), ":77")
            self.assertIn(str(root / "usr/lib/x86_64-linux-gnu"), env["LD_LIBRARY_PATH"])
            self.assertEqual(argv[-2:], ["-xkbdir", str(root / "usr/share/X11/xkb")])
        argv, env = xvfb.command("/usr/bin/Xvfb", ":77")                 # a system Xvfb: started as it is
        self.assertNotIn("-xkbdir", argv)

    @unittest.skipUnless(os.environ.get("AGENTCALL_TEST_XVFB") or shutil.which("Xvfb"), "no Xvfb")
    def test_xvfb_really_starts(self):
        """AGENTCALL_TEST_XVFB=~/.local/share/agentcall/xvfb/root/usr/bin/Xvfb tests an unpacked one."""
        from agentcall import xvfb
        ok, detail = xvfb.probe(os.environ.get("AGENTCALL_TEST_XVFB") or shutil.which("Xvfb"))
        self.assertTrue(ok, detail)


if __name__ == "__main__":
    unittest.main()
