"""连接现场模拟读口的轮询客户端。

按游标续读 feed.py 的 /observations，重连时自动从上次游标补报；事件经
POST 送进回收复投服务。每轮同步服务给出的指令信封到现场 /outbox
（本地仅代表信封已记录，不代表设备已执行），游标持久化到 state 文件，
进程重启也不会漏读或重复判收。
"""

import argparse
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class Poller:
    def __init__(self, source, target, truck, state_path, limit=100):
        self.source = source.rstrip("/")
        self.target = target.rstrip("/")
        self.truck = truck
        self.state_path = Path(state_path)
        self.limit = limit
        self.sent_commands = set()

    def http_json(self, url, body=None, method=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        request = Request(url, data=data, method=method or ("POST" if body else "GET"))
        if body is not None:
            request.add_header("Content-Type", "application/json; charset=utf-8")
        try:
            with urlopen(request, timeout=5) as reply:
                return reply.status, json.load(reply)
        except HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def _load_state(self):
        if self.state_path.exists():
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data.get("after", 0), set(data.get("sent_commands", []))
        return 0, set()

    def load_cursor(self):
        return self._load_state()[0]

    def save_state(self, cursor=None):
        after, sent = self._load_state()
        if cursor is not None:
            after = cursor
        sent |= self.sent_commands
        self.state_path.write_text(
            json.dumps({"truck": self.truck, "after": after,
                        "sent_commands": sorted(sent)}, ensure_ascii=False),
            encoding="utf-8")

    def save_cursor(self, cursor):
        self.save_state(cursor)

    def ensure_truck(self, site=None):
        body = {"truck": self.truck}
        if site is not None:
            body["site"] = site
        status, _ = self.http_json(self.target + "/trucks", body)
        if status not in (201, 409):
            raise RuntimeError(f"建档失败：HTTP {status}")

    def once(self):
        """拉一轮并同步指令，返回 (新事件数, 新指令数)，无数据返回 (0, 0)。"""
        if not self.sent_commands:
            self.sent_commands = self._load_state()[1]
        after = self.load_cursor()
        status, page = self.http_json(
            f"{self.source}/observations?after={after}&limit={self.limit}")
        if status != 200:
            raise RuntimeError(f"读口续读失败：HTTP {status}")
        items = page["items"]
        if items:
            status, reply = self.http_json(
                f"{self.target}/trucks/{self.truck}/events", {"events": items})
            if status != 202:
                raise RuntimeError(f"事件被拒：HTTP {status} {reply}")
            self.save_cursor(page["after"])
        pushed = self.push_commands()
        return len(items), pushed

    def push_commands(self):
        status, report = self.http_json(
            f"{self.target}/trucks/{self.truck}/commands")
        if status != 200:
            raise RuntimeError(f"取指令失败：HTTP {status}")
        pushed = 0
        for envelope in report["commands"]:
            key = json.dumps(envelope, sort_keys=True, ensure_ascii=False)
            if key in self.sent_commands:
                continue
            status, _ = self.http_json(self.source + "/outbox", envelope)
            if status == 202:
                self.sent_commands.add(key)
                pushed += 1
        if pushed:
            self.save_state()
        return pushed

    def run(self, rounds=None):
        self.ensure_truck()
        total_events = total_commands = 0
        done = 0
        while rounds is None or done < rounds:
            events, commands = self.once()
            total_events += events
            total_commands += commands
            done += 1
            if rounds is None and events == 0:
                break
        return {"events": total_events, "commands": total_commands,
                "cursor": self.load_cursor()}

    def watch(self, interval):
        """持续值守：每 interval 秒续读一次，直到进程被中断。"""
        self.ensure_truck()
        import time
        while True:
            events, commands = self.once()
            if events or commands:
                print(json.dumps({"events": events, "commands": commands,
                                  "cursor": self.load_cursor()}, ensure_ascii=False),
                      flush=True)
            time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("truck", help="本车在复投服务中的车次名")
    parser.add_argument("--source", default="http://127.0.0.1:9065")
    parser.add_argument("--target", default="http://127.0.0.1:9070")
    parser.add_argument("--state", default="poll-state.json")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--rounds", type=int, default=None,
                        help="只跑指定轮数；缺省跑到读口无新事件为止")
    parser.add_argument("--watch", type=float, default=None,
                        help="持续值守，按给定秒数间隔轮询（Ctrl-C 退出）")
    args = parser.parse_args()
    poller = Poller(args.source, args.target, args.truck, args.state, args.limit)
    if args.watch is not None:
        poller.watch(args.watch)
    else:
        print(json.dumps(poller.run(args.rounds), ensure_ascii=False))


if __name__ == "__main__":
    main()
