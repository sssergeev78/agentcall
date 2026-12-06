"""A private Asterisk for this node: one SIP extension at the provider, AudioSocket media.

The defaults reproduce the configuration that carried the answered
103 -> 100 calls of 24-28 Nov 2026 (Zadarma internal PBX, TLS 1.2 to
pbx.zadarma.com:5061, SDES-SRTP, PCMU); transport, media encryption and the
provider's source networks are settings of the trunk file, so any SIP
provider with two extensions on one PBX works the same way. Asterisk runs
unprivileged, from packages unpacked under $HOME or from a system install
(asterisk_root "/"). Control is AMI on 127.0.0.1.
"""
from __future__ import annotations

import os
import platform
import re
import queue
import secrets
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

MODULES = (
    "res_sorcery_config res_sorcery_memory res_sorcery_astdb res_pjproject "
    "res_timing_timerfd res_crypto res_srtp res_rtp_asterisk "
    "res_pjsip res_pjsip_authenticator_digest res_pjsip_outbound_authenticator_digest "
    "res_pjsip_outbound_registration res_pjsip_endpoint_identifier_user res_pjsip_endpoint_identifier_ip "
    "res_pjsip_registrar "
    "res_pjsip_session res_pjsip_sdp_rtp res_pjsip_caller_id res_pjsip_nat res_pjsip_pubsub res_pjsip_logger "
    "chan_pjsip bridge_simple app_dial app_stack func_timeout pbx_config codec_ulaw codec_alaw "
    "res_audiosocket app_audiosocket chan_audiosocket func_callerid func_channel app_echo"
).split()


TRANSPORTS = ("tls", "tcp", "udp")


def default_port(transport: str) -> int:
    return 5061 if transport == "tls" else 5060
MEDIA_ENCRYPTION = ("sdes", "no")


@dataclass(frozen=True)
class Trunk:
    """This node's SIP extension (the trunk file, mode 0600, never in git)."""
    login: str                        # Zadarma: "<pbx>-103"
    password: str
    peer_extension: str               # the owner's phone extension on the same PBX, e.g. "100"
    server: str = "pbx.zadarma.com"
    port: int = 5061
    transport: str = "tls"            # tls | tcp | udp
    media_encryption: str = "sdes"    # sdes (SRTP) | no
    networks: tuple[str, ...] = ()    # where the provider sends INVITEs from; () = known default for the server
    more_peers: tuple[str, ...] = ()  # further owner devices (a headset, a desk phone): all ring at once

    def __post_init__(self):
        if self.transport not in TRANSPORTS:
            raise ValueError(f"transport must be one of {TRANSPORTS}, not {self.transport!r}")
        if self.media_encryption not in MEDIA_ENCRYPTION:
            raise ValueError(f"media_encryption must be one of {MEDIA_ENCRYPTION}, not {self.media_encryption!r}")

    def peers(self) -> tuple[str, ...]:
        """Every owner extension: the dot rings them all at once and answers a call from any of them."""
        return (self.peer_extension, *[p for p in self.more_peers if p != self.peer_extension])

    def source_networks(self) -> tuple[str, ...]:
        if self.networks:
            return tuple(self.networks)
        return PROVIDER_NETWORKS.get(self.server.lower(), ())


def multiarch_libdir(root: Path) -> Path:
    """<root>/usr/lib/<triplet> (Debian layout), e.g. x86_64-linux-gnu or aarch64-linux-gnu."""
    for d in sorted(root.glob("usr/lib/*-linux-gnu*")):
        if d.is_dir():
            return d
    return root / "usr/lib" / f"{platform.machine()}-linux-gnu"


def libdir(package: Path) -> Path:
    """The library directory that holds asterisk/modules: Debian multiarch, lib64 (Fedora) or lib (Arch, source)."""
    for pattern in ("usr/lib/*/asterisk/modules", "usr/lib64/asterisk/modules", "usr/lib/asterisk/modules"):
        for d in sorted(package.glob(pattern)):
            return d.parent.parent
    return multiarch_libdir(package)


def library_path(root: Path) -> str:
    """LD_LIBRARY_PATH for a root: its own libraries first (unpacked dependencies live there too)."""
    lib = multiarch_libdir(root)
    dirs = [libdir(root), lib, root / "lib" / lib.name, root / "usr/lib64", root / "usr/lib"]
    seen: list[str] = []
    for d in dirs:
        if d.is_dir() and str(d) not in seen:
            seen.append(str(d))
    return ":".join(seen) or str(lib)


def asterisk_conf(run: Path, package: Path) -> str:
    lib = libdir(package)
    return f"""[directories]
astetcdir => {run}/etc
astmoddir => {lib}/asterisk/modules
astvarlibdir => {package}/usr/share/asterisk
astdbdir => {run}/db
astkeydir => {run}/keys
astdatadir => {package}/usr/share/asterisk
astagidir => {run}/agi
astspooldir => {run}/spool
astrundir => {run}/run
astlogdir => {run}/log
astcachedir => {run}/cache
[options]
nofork=yes
nocolor=yes
verbose=3
[files]
astctlpermissions=0600
"""


def modules_conf() -> str:
    return "[modules]\nautoload=no\n" + "".join(f"load => {m}.so\n" for m in MODULES)


# A provider's SIP servers may send INVITEs from several addresses that DNS hands out in rotation
# (Zadarma 2026-12-05: registered via 185.45.152.164; DNS for identify gave .177 and .200).
# Other providers: put their published signaling networks in the trunk file as "networks".
PROVIDER_NETWORKS = {"pbx.zadarma.com": ("185.45.152.0/24",)}


CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"     # Debian/Ubuntu system bundle
LOCAL_NETS = ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "127.0.0.0/8", "100.64.0.0/10")


def stun_public_ip(server: tuple[str, int] = ("stun.l.google.com", 19302), timeout: float = 3) -> str | None:
    """This host's public address by an RFC 5389 binding request; None if unreachable."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(struct.pack(">HHI12s", 0x0001, 0, 0x2112A442, os.urandom(12)), server)
            data, _ = s.recvfrom(2048)
    except OSError:
        return None
    i = 20
    while i + 4 <= len(data):
        kind, size = struct.unpack_from(">HH", data, i)
        if kind == 0x0020 and size >= 8:   # XOR-MAPPED-ADDRESS
            ip = struct.unpack_from(">I", data, i + 8)[0] ^ 0x2112A442
            return socket.inet_ntoa(struct.pack(">I", ip))
        i += 4 + size + (-size % 4)
    return None


def pjsip_conf(trunk: Trunk, local_ip: str, networks: tuple[str, ...] | None = None,
               public_ip: str | None = None, bind_port: int = 0) -> str:
    """The PJSIP configuration that registered and carried the answered calls of 24-28 Nov 2026.

    Changes: rtp_timeout 5 -> 30 and rtp_keepalive=1, because the bridge
    starts streaming at once and a slow first packet must not drop the call.
    Inbound: INVITEs from the provider's host are matched to this endpoint by
    address and land in [agentcall-in], which admits only the owner's extension.
    NAT: with a public address, SDP announces it for media (the first outbound call of
    2026-12-05 got no audio either way while SDP carried the LAN address); signaling is unchanged.
    """
    nat = "".join(f"local_net={n}\n" for n in LOCAL_NETS) + f"external_media_address={public_ip}\n" if public_ip else ""
    networks = trunk.source_networks() if networks is None else networks
    tls = (f"method=tlsv1_2\nverify_server=yes\nallow_wildcard_certs=yes\nverify_client=yes\n"
           f"require_client_cert=yes\nca_list_file={CA_BUNDLE}\n") if trunk.transport == "tls" else ""
    srtp = ("media_encryption=sdes\nmedia_encryption_optimistic=no\n" if trunk.media_encryption == "sdes"
            else "media_encryption=no\n")
    return f"""[global]
type=global
user_agent=agentcall

[trunk-transport]
type=transport
protocol={trunk.transport}
bind={local_ip}:{int(bind_port)}
{tls}{nat}
[trunk-auth]
type=auth
auth_type=userpass
username={trunk.login}
password={trunk.password}

[trunk-reg]
type=registration
transport=trunk-transport
outbound_auth=trunk-auth
server_uri=sip:{trunk.server}:{trunk.port}
client_uri=sip:{trunk.login}@{trunk.server}
contact_user={trunk.login}
expiration=120
retry_interval=300
forbidden_retry_interval=0
fatal_retry_interval=0
auth_rejection_permanent=yes
max_retries=1

[trunk]
type=endpoint
transport=trunk-transport
context=agentcall-in
disallow=all
allow=ulaw
aors=trunk
outbound_auth=trunk-auth
from_user={trunk.login}
from_domain={trunk.server}
direct_media=no
{srtp}allow_transfer=no
allow_subscribe=no
redirect_method=user
one_touch_recording=no
max_audio_streams=1
max_video_streams=0
ice_support=no
rtp_symmetric=yes
force_rport=yes
rtp_timeout=30
rtp_keepalive=1
media_address={local_ip}

[trunk]
type=aor
contact=sip:{trunk.server}:{trunk.port}
qualify_frequency={25 if trunk.transport == "udp" else 0}

[trunk-identify]
type=identify
endpoint=trunk
match={trunk.server}
""" + "".join(f"match={n}\n" for n in networks)


INBOUND_UUID = "a9e11000-0000-4000-8000-000000000103"   # AudioSocket needs a UUID; one inbound call at a time


def extensions_conf(peer_extension: str | tuple[str, ...] | list[str], ring_seconds: int, max_seconds: int,
                    dial: str | None = None, inbound_port: int | None = None) -> str:
    """Outbound: the dialplan of the answered calls of 24-28 Nov 2026.

    The AudioSocket channel is the caller; Dial() places the INVITE. The
    pre-dial gosub marks the connected line unavailable so From carries the
    same display name ("Anonymous") as the 8 answered calls of 24-28 Nov.

    Several owner extensions: Dial() rings them all at once and the first to answer
    takes the call; any of them may call the dot.

    Inbound: the owner dials the dot's extension. Only the owner's extensions (bare, or
    with the PBX prefix "NNNNNN-") are answered; the call goes to the service over
    AudioSocket. Everything else is hung up. Without a service port, nothing
    inbound is answered. The whole pattern is one group, so the match result that
    GotoIf tests is the whole caller number, never an empty optional group.
    """
    peers = [str(peer_extension)] if isinstance(peer_extension, (str, int)) else [str(p) for p in peer_extension]
    peer = "(" + "|".join(re.escape(p) for p in peers) + ")" if len(peers) > 1 else re.escape(peers[0])
    dial_peers = "&".join(f"PJSIP/{p}@trunk" for p in peers)
    inbound = (f"""[agentcall-in]
exten => _X.,1,Goto(agentcall-in,s,1)
exten => s,1,NoOp(inbound from ${{CALLERID(num)}})
 same => n,GotoIf($["${{CALLERID(num)}}" =~ "^(([0-9]+-)?{peer})$"]?owner)
 same => n,Hangup(21)
 same => n(owner),Set(TIMEOUT(absolute)={int(max_seconds)})
 same => n,Answer()
 same => n,AudioSocket({INBOUND_UUID},127.0.0.1:{int(inbound_port)})
 same => n,Hangup()
""" if inbound_port else """[agentcall-in]
exten => s,1,Hangup(21)
exten => _X.,1,Hangup(21)
""")
    return f"""[general]
static=yes
writeprotect=yes
[agentcall]
exten => owner,1,Set(TIMEOUT(absolute)={int(max_seconds)})
 same => n,Dial({dial or dial_peers},{int(ring_seconds)},ib(agentcall-cap^s^1))
 same => n,Hangup()
[agentcall-cap]
exten => s,1,Set(TIMEOUT(absolute)={int(max_seconds)})
 same => n,Set(CONNECTEDLINE(pres)=unavailable)
 same => n,Return()
{inbound}"""


def manager_conf(port: int, secret: str) -> str:
    return f"""[general]
enabled=yes
port={port}
bindaddr=127.0.0.1

[agentcall]
secret={secret}
deny=0.0.0.0/0.0.0.0
permit=127.0.0.1/255.255.255.255
read=system,call,command,originate,reporting
write=system,call,command,originate
"""


def free_sip_port(transport: str) -> int:
    """A free local port for a udp/tcp transport: Asterisk turns port 0 into 5060 there, which a system
    Asterisk or a desktop softphone may already hold. TLS keeps port 0 (the proven configuration)."""
    kind = socket.SOCK_DGRAM if transport == "udp" else socket.SOCK_STREAM
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("0.0.0.0", 0))
        return s.getsockname()[1]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def local_ipv4() -> str:
    """Source address of the default route (what the Nov 24 config bound to)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("1.1.1.1", 9))
        return s.getsockname()[0]


class AMI:
    """Minimal Asterisk Manager Interface client (events go to a queue)."""

    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.settimeout(None)
        self.events: queue.Queue = queue.Queue()
        self._responses: dict[str, queue.Queue] = {}
        self._lock = threading.Lock()
        self._n = 0
        self._buf = b""
        self.sock.recv(1024)  # banner line
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        try:
            while True:
                data = self.sock.recv(65536)
                if not data:
                    break
                self._buf += data
                while b"\r\n\r\n" in self._buf:
                    raw, self._buf = self._buf.split(b"\r\n\r\n", 1)
                    msg: dict = {}
                    for line in raw.decode(errors="replace").split("\r\n"):
                        k, _, v = line.partition(": ")
                        if k == "Output":
                            msg.setdefault("Output", []).append(v)
                        elif k:
                            msg[k] = v
                    aid = msg.get("ActionID")
                    if "Response" in msg and aid in self._responses:
                        self._responses[aid].put(msg)
                    elif "Event" in msg:
                        self.events.put(msg)
        except OSError:
            pass
        self.events.put({"Event": "_AMIClosed"})

    def action(self, name: str, timeout: float = 10, **fields) -> dict:
        with self._lock:
            self._n += 1
            aid = f"ac{self._n}"
        q: queue.Queue = queue.Queue()
        self._responses[aid] = q
        lines = [f"Action: {name}", f"ActionID: {aid}"]
        for k, v in fields.items():
            for item in (v if isinstance(v, list) else [v]):
                lines.append(f"{k}: {item}")
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(f"AMI {name}: no reply in {timeout} s") from None
        finally:
            self._responses.pop(aid, None)

    def command(self, cli: str) -> str:
        r = self.action("Command", Command=cli)
        out = r.get("Output", [])
        return "\n".join(out) if isinstance(out, list) else str(out)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class PBX:
    def __init__(self, package: Path, run: Path, trunk: Trunk, ring_seconds: int, max_seconds: int,
                 dial: str | None = None, extra_dialplan: str = "", inbound_port: int | None = None,
                 public_ip: str | None = None, sip_debug: bool = False):
        """dial/extra_dialplan exist only so the offline test can answer with a local Echo()."""
        self.dial = dial
        self.inbound_port = inbound_port
        self.public_ip = public_ip
        self.sip_debug = sip_debug
        self.extra_dialplan = extra_dialplan
        self.package = package
        self.run = run
        self.trunk = trunk
        self.ring_seconds = ring_seconds
        self.max_seconds = max_seconds
        self.proc: subprocess.Popen | None = None
        self.ami: AMI | None = None
        self.log = run / "asterisk.out"

    def start(self, timeout: float = 15) -> None:
        self._ami_tmp_before = set(Path("/tmp").glob("ast-ami-*"))
        for sub in ("etc", "db", "keys", "agi", "spool", "run", "log", "cache"):
            (self.run / sub).mkdir(parents=True, exist_ok=True)
        os.chmod(self.run, 0o700)
        port, secret = free_port(), secrets.token_hex(16)
        etc = self.run / "etc"
        files = {
            "asterisk.conf": asterisk_conf(self.run, self.package),
            "modules.conf": modules_conf(),
            "pjsip.conf": pjsip_conf(self.trunk, local_ipv4(), public_ip=self.public_ip,
                                     bind_port=0 if self.trunk.transport == "tls" else free_sip_port(self.trunk.transport)),
            "extensions.conf": extensions_conf(self.trunk.peers(), self.ring_seconds, self.max_seconds,
                                               self.dial, self.inbound_port) + self.extra_dialplan,
            "manager.conf": manager_conf(port, secret),
            "logger.conf": "[general]\n[logfiles]\nconsole => notice,warning,error,verbose\n",
            "rtp.conf": "[general]\nrtpstart=32200\nrtpend=32300\nicesupport=no\n",
            "http.conf": "[general]\nenabled=no\n",
            "cdr.conf": "[general]\nenable=no\n",
            "cel.conf": "[general]\nenable=no\n",
        }
        for name, text in files.items():
            path = etc / name
            path.write_text(text)
            os.chmod(path, 0o600)
        env = dict(os.environ, LD_LIBRARY_PATH=library_path(self.package))
        binary = self.package / "usr/sbin/asterisk"
        out = open(self.log, "wb")
        self._out = out
        self.proc = subprocess.Popen([str(binary), "-C", str(etc / "asterisk.conf"), "-f", "-n", "-vvv"],
                                     env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"asterisk exited early ({self.proc.returncode}); see {self.log}")
            try:
                ami = AMI(port)
                r = ami.action("Login", Username="agentcall", Secret=secret)
                if r.get("Response") == "Success":
                    self.ami = ami
                    break
                ami.close()
            except OSError:
                pass
            time.sleep(0.3)
        if self.ami is None:
            raise RuntimeError("AMI did not come up")
        # Wait (best effort) until the core is fully booted before using PJSIP.
        boot_deadline = time.monotonic() + 10
        while time.monotonic() < boot_deadline:
            if "Asterisk Ready" in self.log.read_text(errors="replace"):
                break
            time.sleep(0.3)
        if self.sip_debug:     # SIP messages into asterisk.out, for one diagnosis; off by default
            self.ami.command("pjsip set logger on")

    def wait_registered(self, timeout: float = 25) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = self.ami.command("pjsip show registrations")
            for line in text.splitlines():
                if "trunk-reg" in line and "Registered" in line:
                    return True
                if "trunk-reg" in line and "Rejected" in line:
                    return False
            time.sleep(0.5)
        return False

    def originate(self, audiosocket_port: int, call_uuid: str) -> None:
        """Originate the outbound call through AMI."""
        r = self.ami.action(
            "Originate",
            Channel=f"AudioSocket/127.0.0.1:{audiosocket_port}/{call_uuid}/c(slin)",
            Context="agentcall", Exten="owner", Priority="1",
            Timeout="10000", Async="true",
        )
        if r.get("Response") != "Success":
            raise RuntimeError(f"originate refused: {r.get('Message')}")

    def wait_answer(self, call_uuid: str, timeout: float) -> str:
        """Wait for the phone leg: 'answered', 'no_answer', 'busy', 'failed' or 'timeout'."""
        status = {"ANSWER": "answered", "NOANSWER": "no_answer", "BUSY": "busy",
                  "CANCEL": "no_answer", "CONGESTION": "failed", "CHANUNAVAIL": "failed"}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                ev = self.ami.events.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                break
            name, chan = ev.get("Event"), ev.get("Channel", "")
            if name == "DialEnd" and call_uuid in chan:
                return status.get(ev.get("DialStatus", ""), "failed")
            if name == "OriginateResponse" and ev.get("Response") == "Failure":
                return "failed"
            if name == "Hangup" and call_uuid in chan:
                return "failed"
            if name == "_AMIClosed":
                return "failed"
        return "timeout"

    def registered(self) -> bool:
        try:
            text = self.ami.command("pjsip show registrations") if self.ami else ""
        except Exception:
            return False
        return any("trunk-reg" in ln and "Registered" in ln for ln in text.splitlines())

    def hangup_call(self, call_uuid: str) -> None:
        """Hang up every channel of this call (the AudioSocket leg and the phone it is bridged to)."""
        if not self.ami:
            return
        try:
            text = self.ami.command("core show channels concise")
            mine = [ln.split("!")[0] for ln in text.splitlines() if call_uuid in ln]
            bridged = [ln.split("!")[0] for ln in text.splitlines()
                       if any(m in ln for m in mine) and ln.split("!")[0] not in mine]
            for ch in mine + bridged:
                self.ami.action("Hangup", Channel=ch)
        except Exception:
            pass

    def channel_count(self, call_uuid: str) -> int:
        try:
            return sum(call_uuid in ln for ln in self.ami.command("core show channels concise").splitlines())
        except Exception:
            return -1

    def hangup_all(self) -> None:
        if self.ami:
            try:
                self.ami.command("channel request hangup all")
            except Exception:
                pass

    def unregister(self, timeout: float = 3) -> None:
        """Send REGISTER with Expires: 0 so the provider drops this node's binding."""
        if not self.ami:
            return
        try:
            self.ami.command("pjsip send unregister trunk-reg")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                text = self.ami.command("pjsip show registrations")
                if not any("trunk-reg" in ln and "Registered" in ln for ln in text.splitlines()):
                    return
                time.sleep(0.3)
        except Exception:
            pass

    def stop(self) -> None:
        self.hangup_all()
        self.unregister()
        if self.ami:
            try:   # Asterisk exits without answering this one: do not wait for a reply
                self.ami.action("Command", timeout=0.5, Command="core stop now")
            except Exception:
                pass
            self.ami.close()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if getattr(self, "_out", None):
            self._out.close()
        # "core stop now" exits before Asterisk deletes its AMI command output files: remove our empty ones.
        for f in set(Path("/tmp").glob("ast-ami-*")) - getattr(self, "_ami_tmp_before", set()):
            try:
                if f.is_file() and f.stat().st_size == 0 and f.stat().st_uid == os.getuid():
                    f.unlink()
            except OSError:
                pass
