from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
import stat
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from core.common.diagnostic_log import log_event

logger = logging.getLogger(__name__)

# 宿主出口：声明了 host_egress 的 Workload 经这个 SOCKS5 入口访问网络（只有 CONNECT，无认证）。
# 监听 unix socket，不占宿主端口、不经宿主防火墙；连接由宿主上的本进程发起，
# 默认按宿主 DNS 解析，localhost 是宿主本机。只有显式配置的域名才交给本机 SOCKS5。
EGRESS_SOCKET_NAME = "socks.sock"
_CONNECT_TIMEOUT_S = 30.0
_CHUNK = 65536
# 看守间隔即入口丢失后的最长恢复时间。
_WATCH_INTERVAL_S = 2.0
_PROBE_TIMEOUT_S = 1.0
_DNS_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")


@dataclass(frozen=True, slots=True)
class EgressProxy:
    """宿主显式配置的无认证环回 SOCKS5，仅匹配指定的 443 目的域名。"""

    port: int
    hosts: frozenset[str]

    @classmethod
    def parse(cls, port: str, hosts: str) -> EgressProxy | None:
        if not port and not hosts:
            return None
        if not (port.isascii() and port.isdecimal() and len(port) <= 5 and 1 <= int(port) <= 65535):
            raise ValueError("AKASHIC_HOST_EGRESS_SOCKS_PORT 必须是 1 到 65535 的整数")
        entries = frozenset(host.strip().lower().removesuffix(".") for host in hosts.split(","))
        if any(len(host) > 253 or not _DNS_NAME.fullmatch(host) or host.rsplit(".", 1)[-1].isdecimal()
               for host in entries):
            raise ValueError("AKASHIC_HOST_EGRESS_PROXY_HOSTS 必须是逗号分隔的完整 ASCII DNS 域名，不接受通配符或 IP")
        return cls(int(port), entries)

    def matches(self, host: str, port: int) -> bool:
        return port == 443 and host.lower().removesuffix(".") in self.hosts

    async def connect(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write(b"\x05\x01\x00")
            await writer.drain()
            if await reader.readexactly(2) != b"\x05\x00":
                raise OSError("本机 SOCKS5 入口未接受无认证协商")
            # 保留客户端给的 DNS 名称，由上游代理解析，不使用宿主 getaddrinfo 的结果。
            name = host.encode("ascii")
            writer.write(bytes((5, 1, 0, 3, len(name))) + name + port.to_bytes(2, "big"))
            await writer.drain()
            version, status, reserved, kind = await reader.readexactly(4)
            if (version, status, reserved) != (5, 0, 0) or await _read_host(reader, kind) is None:
                raise OSError("本机 SOCKS5 入口未建立连接")
            await reader.readexactly(2)
        except BaseException:
            writer.close()
            raise
        return reader, writer


class EgressPathError(RuntimeError):
    """监听路径被不属于本实例的东西占着；不删除、不覆盖，等它消失后再绑定。"""


# 宿主出口的唯一生命周期 owner：绑定 socket，按 inode 看守路径，路径丢失时就地重绑。
# 已建立的连接属于旧 listener，重绑不打断它们；Bridge、Core 与 Workload 都不需要重启。
class HostEgress:
    def __init__(self, directory: Path, *, tcp_mss: int | None = None, proxy: EgressProxy | None = None) -> None:
        self._tcp_mss = tcp_mss
        self._proxy = proxy
        self._directory = directory
        self._path = directory / EGRESS_SOCKET_NAME
        self._server: asyncio.AbstractServer | None = None
        self._identity: tuple[int, int] | None = None
        self._problem: str | None = None
        self._watch: asyncio.Task[None] | None = None

    @property
    def ready(self) -> bool:
        return self._server is not None and self._problem is None

    # 首次绑定失败只记原因：看守任务照常启动，路径空出来后自己接上。
    async def start(self) -> None:
        try:
            await self._bind()
        except (OSError, EgressPathError) as error:
            self._report(str(error))
        else:
            log_event(logger, logging.INFO, "host_egress.started", outcome="ready")
        self._watch = asyncio.create_task(self._watch_path(), name="host-egress-watch")

    async def close(self) -> None:
        if self._watch is not None:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)
        self._release()

    async def _watch_path(self) -> None:
        while True:
            await asyncio.sleep(_WATCH_INTERVAL_S)
            if self._owns_path():
                self._report(None)
                continue
            try:
                await self._bind()
            except (OSError, EgressPathError) as error:
                self._report(str(error))
                continue
            if self._problem is None:
                log_event(logger, logging.WARNING, "host_egress.rebound",
                          message=f"监听路径丢失，已就地重新绑定: {self._path}", outcome="ready")
            self._report(None)

    # 1. 路径仍是本实例绑定的 socket（同一 dev/inode）才算健康。
    def _owns_path(self) -> bool:
        try:
            current = self._path.lstat()
        except FileNotFoundError:
            return False
        return self._identity == (current.st_dev, current.st_ino)

    # 2. 清出路径后自己 bind：bind 不会替换已存在的路径，并发的另一个 owner 只会让本次失败。
    async def _bind(self) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        await self._clear_stale()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(self._path))
            # Workload 与 Bridge 用同一个宿主用户身份运行；组可写留给按组授权的部署。
            os.chmod(self._path, 0o660)
            handler = partial(_handle, tcp_mss=self._tcp_mss, proxy=self._proxy)
            server = await asyncio.start_unix_server(handler, sock=sock)
        except BaseException:
            sock.close()
            raise
        bound = self._path.lstat()
        self._release()
        self._server, self._identity = server, (bound.st_dev, bound.st_ino)

    # 3. 只清理本用户留下、已无人监听的 socket；普通文件、他人的或仍在监听的都明确拒绝。
    async def _clear_stale(self) -> None:
        try:
            found = self._path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(found.st_mode):
            raise EgressPathError(f"出口路径被非 socket 占用: {self._path}")
        if found.st_uid != os.getuid():
            raise EgressPathError(f"出口 socket 属于其他用户: {self._path}")
        if await _listening(self._path):
            raise EgressPathError(f"出口 socket 已有其他进程监听: {self._path}")
        current = self._path.lstat()
        if (current.st_dev, current.st_ino) == (found.st_dev, found.st_ino):
            self._path.unlink()

    # 停止旧 listener；路径只在仍是自己的 inode 时删除，不碰别人新建的入口。
    def _release(self) -> None:
        if self._server is not None:
            self._server.close()
        if self._identity is not None and self._owns_path():
            self._path.unlink(missing_ok=True)
        self._server, self._identity = None, None

    # 只在状态变化时记一次：丢失、恢复、无法恢复的原因都进日志。
    def _report(self, problem: str | None) -> None:
        if problem == self._problem:
            return
        if problem is None:
            log_event(logger, logging.INFO, "host_egress.recovered", outcome="ready")
        else:
            log_event(logger, logging.WARNING, "host_egress.unavailable", message=problem, outcome="failed")
        self._problem = problem


async def _listening(path: Path) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(path)), _PROBE_TIMEOUT_S)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


def parse_tcp_mss(value: str) -> int | None:
    """未配置时完全沿用系统默认。配置错误在启动监听前报告。"""
    if not value:
        return None
    if not (value.isascii() and value.isdecimal() and len(value) <= 4 and 536 <= int(value) <= 8960):
        raise ValueError("AKASHIC_HOST_EGRESS_TCP_MSS 必须是 536 到 8960 的整数")
    if not hasattr(socket, "TCP_MAXSEG"):
        raise ValueError("当前系统不支持 TCP_MAXSEG")
    return int(value)


async def _connect(host: str, port: int, tcp_mss: int | None) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if tcp_mss is None:
        return await asyncio.open_connection(host, port)
    # 必须在 SYN 之前设置；事后更改 relay 的读写块大小不会改变对端的分段。
    loop = asyncio.get_running_loop()
    addresses = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    last_error: OSError = OSError("宿主 DNS 未返回可用的 TCP 地址")
    for family, kind, proto, _, address in addresses:
        sock = None
        try:
            sock = socket.socket(family, kind, proto)
            sock.setblocking(False)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, tcp_mss)
            await loop.sock_connect(sock, address)
            streams = await asyncio.open_connection(sock=sock)
            sock = None  # 之后由 StreamWriter 关闭。
            return streams
        except OSError as exc:
            last_error = exc
        finally:
            if sock is not None:
                sock.close()
    raise last_error


# 一条连接：协商无认证，读 CONNECT 目标，在宿主上连过去，然后双向转发到任一侧关闭。
async def _handle(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, tcp_mss: int | None, proxy: EgressProxy | None,
) -> None:
    upstream: asyncio.StreamWriter | None = None
    try:
        # 1. 协商：只接受"无认证"。
        version, count = await reader.readexactly(2)
        methods = await reader.readexactly(count)
        if version != 5 or 0 not in methods:
            writer.write(b"\x05\xff")
            return
        writer.write(b"\x05\x00")
        # 2. 请求：只支持 CONNECT；目标可以是 IPv4、域名或 IPv6。
        version, command, _, kind = await reader.readexactly(4)
        host = await _read_host(reader, kind)
        port = int.from_bytes(await reader.readexactly(2), "big")
        if version != 5 or command != 1 or host is None:
            writer.write(_reply(7 if host is not None else 8))
            return
        # 3. 命中只尝试代理；未命中沿原宿主路径（包括其 MSS 设置），不在两者之间回落。
        if proxy is not None and proxy.matches(host, port):
            connect = proxy.connect(host, port)
        else:
            connect = _connect(host, port, tcp_mss)
        try:
            upstream_reader, upstream = await asyncio.wait_for(connect, _CONNECT_TIMEOUT_S)
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            writer.write(_reply(5))
            return
        writer.write(_reply(0))
        await asyncio.gather(_pipe(reader, upstream), _pipe(upstream_reader, writer))
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        for stream in (upstream, writer):
            if stream is not None:
                stream.close()


async def _read_host(reader: asyncio.StreamReader, kind: int) -> str | None:
    if kind == 1:
        return socket.inet_ntop(socket.AF_INET, await reader.readexactly(4))
    if kind == 3:
        length = (await reader.readexactly(1))[0]
        return (await reader.readexactly(length)).decode("ascii", errors="replace")
    if kind == 4:
        return socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
    return None


def _reply(code: int) -> bytes:
    return bytes((5, code, 0, 1, 0, 0, 0, 0, 0, 0))


# 一个方向读到 EOF 时只关写端，另一个方向照常收完。
async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(_CHUNK):
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (ConnectionError, OSError):
        writer.close()
