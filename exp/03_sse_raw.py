"""exp/03_sse_raw.py — 手写 SSE 生产者，观察线上字节与「少写一个换行」的后果。

用法：
    python exp/03_sse_raw.py           # 起临时服务 → 自动跑 curl -sN → 打印 repr/od -c 对照
    python exp/03_sse_raw.py --serve   # 起在 8765 端口，自己手动 curl -N 观察

服务：/ok 每 0.3s 发一帧，共 3 帧，每帧形如
    event: tick
    id: 1
    retry: 3000
    : heartbeat 1
    data: {"n": 1}
    <空行>
/broken 完全相同，但第 3 帧结尾故意只写一个换行（省掉空行），然后关闭连接。

====== 观察记录（macOS 实测，2026-12-08） ======

一、正常帧的原始字节
一个事件在线上就是 6 行文本，以「空行」结束：
    event: tick\\n
    id: 1\\n
    retry: 3000\\n
    : heartbeat 1\\n      ← 冒号开头 = 注释行，客户端必须忽略，只当保活心跳
    data: {"n": 1}\\n
    \\n                   ← 空行 = 帧结束；少了它，上面的 data 永远不算一个事件
curl -sN 的 body 用 repr() 看，每个事件都以 '...}\\n\\n' 收尾；od -c 里 data 行尾和
空行各有一个 \\n（没有 \\r —— 服务端只写 LF，规范接受单独 LF；\\r\\n\\r\\n 同样合法）。
实测 /ok：180 字节 = 3 块 × 60 字节，按空行切出 3 个完整事件、残留 0 字节。

二、curl -N 的行为
curl 不是 SSE 解析器：-N 只关掉它自己的输出缓冲，字节到一块打印一块。
脚本用裸 socket 逐块计时，实测 t≈0.00s / 0.30s / 0.61s 各到一块（每块 60 字节，
间隔有 ±0.01s 调度抖动），说明服务端在逐帧推，客户端也没有攒到最后一次性出。

三、故意少写一个换行（/broken 最后一帧不写空行，然后关连接）
- 字节层面：/broken 共 179 字节，和 /ok 只差最后 1 个字节（18 个 \\n → 17 个）；
  最后一帧的 event/id/retry/注释/data 都完整到达（末块 59 字节 vs 正常的 60），
  缺的只是结尾那个空行。
- curl -N：不报错、不卡住、正常退出（exit 0），最后一帧看起来和正常几乎一样 ——
  光看 curl 很容易误判「没问题」。
- 真 SSE 客户端（按空行分帧）：实测只切出 2 个完整事件，第 3 帧的 59 字节一直躺在
  缓冲区里等空行。
  · 连接保持不关 → 第 3 个事件永远不触发：静默卡住，没有报错；
  · 连接关闭（本例）→ 规范要求丢弃未以空行结束的事件，第 3 帧被静默吞掉。
  结论：不是报错，也不是攒到最后一次性出，而是这一帧被静默丢弃。
"""
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FRAMES = 3
INTERVAL_S = 0.3
RETRY_MS = 3000
MANUAL_PORT = 8765


def frame_bytes(n: int, terminated: bool = True) -> bytes:
    """一帧 = event/id/retry/注释心跳/data + 空行；terminated=False 时省掉空行。"""
    body = (
        f"event: tick\n"
        f"id: {n}\n"
        f"retry: {RETRY_MS}\n"
        f": heartbeat {n}\n"
        f'data: {{"n": {n}}}\n'
    ).encode()
    return body + b"\n" if terminated else body


class SSEHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        broken = self.path.startswith("/broken")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        for n in range(1, FRAMES + 1):
            self.wfile.write(frame_bytes(n, terminated=not (broken and n == FRAMES)))
            self.wfile.flush()
            if n < FRAMES:
                time.sleep(INTERVAL_S)

    def log_message(self, *_args: object) -> None:
        pass


def curl_body(url: str) -> bytes:
    return subprocess.run(
        ["curl", "-sN", url], check=True, capture_output=True, timeout=15
    ).stdout


def split_events(raw: bytes) -> tuple[list[bytes], bytes]:
    """只按空行分帧：返回 (被空行终结的完整帧, 未终结的残留字节)。"""
    frames: list[bytes] = []
    rest = raw
    while (i := rest.find(b"\n\n")) != -1:
        frames.append(rest[:i])
        rest = rest[i + 2 :]
    return frames, rest


def od_c(raw: bytes) -> str:
    return subprocess.run(["od", "-c"], input=raw, capture_output=True).stdout.decode()


def read_body_chunks(port: int, path: str) -> list[tuple[float, bytes]]:
    """裸 socket 读取，记录每块 body 的到达时刻（t 从建连前起算）。"""
    start = time.monotonic()
    chunks: list[tuple[float, bytes]] = []
    buf = b""
    header_done = False
    with socket.create_connection(("127.0.0.1", port)) as sock:
        sock.sendall(f"GET {path} HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n".encode())
        while True:
            part = sock.recv(4096)
            if not part:
                return chunks
            now = time.monotonic() - start
            if not header_done:
                buf += part
                if b"\r\n\r\n" not in buf:
                    continue
                _, buf = buf.split(b"\r\n\r\n", 1)
                header_done = True
                if not buf:
                    continue
                part, buf = buf, b""
            chunks.append((now, part))


def demo(port: int) -> None:
    bodies: dict[str, bytes] = {}
    for path in ("/ok", "/broken"):
        raw = curl_body(f"http://127.0.0.1:{port}{path}")
        bodies[path] = raw
        frames, rest = split_events(raw)
        print(f"=== curl -sN /{path.lstrip('/')} ===")
        print(f"body {len(raw)} 字节，按空行切出 {len(frames)} 个完整事件，残留 {len(rest)} 字节")
        print(f"repr: {raw!r}")
        print("od -c:")
        print(od_c(raw), end="")

    ok, broken = bodies["/ok"], bodies["/broken"]
    print(f"=== 正常 vs 少换行 === 长度 {len(ok)} vs {len(broken)}，"
          f"只差 {len(ok) - len(broken)} 字节：末尾 {ok[-10:]!r} vs {broken[-10:]!r}")

    print("=== 逐块到达时间（裸 socket） ===")
    for path in ("/ok", "/broken"):
        print(f"{path}:")
        for t, part in read_body_chunks(port, path):
            print(f"  t={t:4.2f}s len={len(part):>3} {part[:34]!r}...")

    print(f"手动观察：python {sys.argv[0]} --serve  然后用 curl -N 访问 /ok 与 /broken")


def serve_forever() -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", MANUAL_PORT), SSEHandler)
    print(f"curl -N http://127.0.0.1:{MANUAL_PORT}/ok")
    print(f"curl -N http://127.0.0.1:{MANUAL_PORT}/broken")
    print("Ctrl-C 退出")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def main() -> int:
    if "--serve" in sys.argv:
        serve_forever()
        return 0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), SSEHandler)
    port: int = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        demo(port)
    finally:
        srv.shutdown()
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
