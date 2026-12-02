"""回收复投服务的 HTTP 层。

会话按 truck 隔离，一辆车一次判定一个 ``TruckSession``；下一车用新 truck
建档即可，架规格可在建档时随 site 替换。线程内只做短临界区更新，判定在
快照上计算，读口不会阻塞录入。

路由：

* POST /trucks            建档：{"truck", "site"(可选，默认载入场地文件)}
* POST /trucks/<id>/events 录入一批事件（可重复调用，按 cursor 去重）
* GET  /trucks/<id>/report 完整判定报告
* GET  /trucks/<id>/racks?state=adjustable|pending|returned
* GET  /trucks/<id>/stacks
* GET  /trucks/<id>/load
* GET  /trucks/<id>/drops
* GET  /trucks/<id>/corrections
* GET  /trucks/<id>/reservations
* GET  /trucks/<id>/commands 待发给现场设备的指令信封
* GET  /trucks             已建档车次
"""

import json
from pathlib import Path
from threading import Lock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from recycle import EvidenceError, TruckSession

DEFAULT_SITE = Path(__file__).with_name("fixtures") / "site.json"


class Registry:
    def __init__(self, default_site):
        self.default_site = default_site
        self.sessions = {}
        self.lock = Lock()

    def create(self, truck, site=None):
        with self.lock:
            if truck in self.sessions:
                raise KeyError(truck)
            if site is None:
                site = json.loads(Path(self.default_site).read_text(encoding="utf-8"))
            self.sessions[truck] = TruckSession(truck, site)
            return self.sessions[truck]

    def get(self, truck):
        with self.lock:
            return self.sessions[truck]

    def list_trucks(self):
        with self.lock:
            return sorted(self.sessions)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def answer(self, code, document):
        raw = json.dumps(document, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= 1_048_576:
            raise ValueError("请求体为空或超过 1MB")
        return json.loads(self.rfile.read(length))

    def do_GET(self):
        try:
            self._get()
        except Exception as exc:  # 兜底：任何判定异常都回 JSON，不断连接
            self.answer(500, {"error": f"服务内部错误：{exc}"})

    def _get(self):
        from urllib.parse import urlsplit, parse_qs
        url = urlsplit(self.path)
        parts = [p for p in url.path.split("/") if p]
        query = parse_qs(url.query)
        if parts == ["trucks"]:
            self.answer(200, {"trucks": self.server.registry.list_trucks()})
            return
        if len(parts) < 2 or parts[0] != "trucks":
            self.answer(404, {"error": "没有该读口"})
            return
        truck, resource = parts[1], parts[2:]
        try:
            session = self.server.registry.get(truck)
        except KeyError:
            self.answer(404, {"error": f"车次 {truck} 未建档"})
            return
        report = session.report()
        if not resource or resource == ["report"]:
            self.answer(200, report)
            return
        name = resource[0]
        if name == "racks":
            state = query.get("state", [None])[0]
            racks = report["racks"]
            if state is not None:
                if state not in ("adjustable", "pending", "returned"):
                    self.answer(400, {"error": "state 仅支持 adjustable/pending/returned"})
                    return
                racks = {r: v for r, v in racks.items() if v.get(state)}
            self.answer(200, {"racks": racks})
        elif name == "stacks":
            self.answer(200, {"stacks": report["stacks"]})
        elif name == "load":
            self.answer(200, report["load"])
        elif name == "drops":
            self.answer(200, {"drops": report["drop_plan"]})
        elif name == "corrections":
            self.answer(200, {"corrections": report["corrections"]})
        elif name == "reservations":
            self.answer(200, {"reservations": report["reservations"]})
        elif name == "commands":
            self.answer(200, {"commands": report["commands"]})
        else:
            self.answer(404, {"error": "没有该读口"})

    def do_POST(self):
        try:
            self._post()
        except Exception as exc:
            self.answer(500, {"error": f"服务内部错误：{exc}"})

    def _post(self):
        from urllib.parse import urlsplit
        parts = [p for p in urlsplit(self.path).path.split("/") if p]
        try:
            body = self.read_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self.answer(400, {"error": str(exc)})
            return
        if parts == ["trucks"]:
            truck = body.get("truck")
            if not isinstance(truck, str) or not truck:
                self.answer(400, {"error": "请提供车次名 truck"})
                return
            try:
                self.server.registry.create(truck, body.get("site"))
            except KeyError:
                self.answer(409, {"error": f"车次 {truck} 已存在"})
                return
            except KeyError as exc:
                self.answer(400, {"error": f"场地约定缺少字段：{exc}"})
                return
            self.answer(201, {"truck": truck, "accepted_cursors": []})
            return
        if len(parts) == 3 and parts[0] == "trucks" and parts[2] == "events":
            try:
                session = self.server.registry.get(parts[1])
            except KeyError:
                self.answer(404, {"error": f"车次 {parts[1]} 未建档"})
                return
            events = body.get("events")
            if not isinstance(events, list):
                self.answer(400, {"error": "events 应为事件数组"})
                return
            try:
                accepted = session.ingest(events)
            except (EvidenceError, KeyError, ValueError, TypeError) as exc:
                self.answer(422, {"error": f"事件与实物约束冲突：{exc}"})
                return
            self.answer(202, {"truck": session.truck_id, "accepted_cursors": accepted})
            return
        self.answer(404, {"error": "没有该写口"})


class Service(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, default_site):
        super().__init__(("127.0.0.1", port), Handler)
        self.registry = Registry(default_site)


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=9070)
    parser.add_argument("--site", default=str(DEFAULT_SITE))
    args = parser.parse_args()
    service = Service(args.port, args.site)
    print(f"回收复投服务 http://127.0.0.1:{service.server_port}", flush=True)
    try:
        service.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        service.server_close()


if __name__ == "__main__":
    main()
