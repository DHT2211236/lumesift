"""CP15：回环模拟服务的回包逻辑（HTTP 服务与离线协议测试共用）。只用于测试；照片为合成 JPEG。

- /v1/chat/completions 与 /v1/responses（v42 图片会话用 Responses API：首个请求带图与照片清单，后续以 previous_response_id 续用）。
- 题材识别（请求体含「分类合同」）→ test_v42.classification(pid)；逐维评分（「本次仅判断Dn」）→ test_v42.observation(pid, rubric, dimension)。
  照片 ID 以已知合成照片的 scoring.photo_id 匹配；续用会话时取该会话记录的照片与 rubric。
- 每个回包先经应用自身 contract 校验，失败原因写入日志；同步点 hold 可让请求停住直到 release。
"""
import json, re, threading, time, uuid


class LoopbackLLM:
    def __init__(self, known_ids):
        self.known = set(known_ids)
        self.sessions = {}  # response_id → {"ids": [...], "rubric": {...}}
        self.log = []
        self.lock = threading.Lock()
        self.fail_times = 0
        self.gate = threading.Event(); self.gate.set()   # set＝放行；clear＝请求停住
        self.arrived = threading.Event()                  # 有请求到达
        self.blocked = threading.Event()                  # CP18：有请求到达时门已关闭、确实停在屏障上
        self.block_when = None                            # CP19：到达时在锁内判定是否阻挡（返回 True 则当场关门并挂起本请求）
        self.blocked_mono = None
        # CP21：逐个放行（turnstile）。开启后每个到达的请求先停住，由测试线程在确认已持久化状态后逐个放行；
        # 测试判定「已有照片出分」后不再放行，当时停住的请求即为被服务端门闩扣住的后一请求。
        self.turn = threading.Condition()
        self.turnstile = False
        self.tickets = 0
        self.waiting = []            # 正停在 turnstile 的请求标记（dict）
        self.admitted = 0

    def hold(self):
        self.gate.clear()

    def release(self):
        self.gate.set()

    def turnstile_on(self):
        with self.turn:
            self.turnstile, self.tickets, self.waiting, self.admitted = True, 0, [], 0

    def turnstile_off(self):
        with self.turn:
            self.turnstile = False
            self.turn.notify_all()

    def wait_for_waiting(self, timeout):
        with self.turn:
            return self.turn.wait_for(lambda: bool(self.waiting), timeout)

    def admit_one(self):
        with self.turn:
            self.tickets += 1
            self.admitted += 1
            self.turn.notify_all()

    def block_waiting(self):
        """把此刻停住的请求标为被门闩扣住；返回最早一个的到达时刻。"""
        with self.turn:
            for token in self.waiting:
                token["blocked"] = True
            first = min((t["arrived_mono"] for t in self.waiting), default=None)
        with self.lock:
            if first is not None and not self.blocked.is_set():
                self.blocked_mono = first
                self.blocked.set()
        return first

    def _turnstile(self, arrived_mono):
        if not self.turnstile:
            return False
        token = {"arrived_mono": arrived_mono, "blocked": False}
        with self.turn:
            if not self.turnstile:
                return False
            self.waiting.append(token)
            self.turn.notify_all()
            while self.turnstile and self.tickets == 0:
                self.turn.wait(0.05)
            if self.turnstile:
                self.tickets -= 1
            self.waiting.remove(token)
        return token["blocked"]

    def _parse(self, body):
        text = json.dumps({k: v for k, v in body.items() if k not in {"tools"}}, ensure_ascii=False)
        ids = [pid for pid in dict.fromkeys(re.findall(r"[0-9a-f]{24}", text)) if pid in self.known]
        rubric = {}
        for pid in ids:
            m = re.search(pid + r'[^{}]{0,240}?"?rubric_id"?\s*[:=]\s*"?([a-z_]+)', text)
            rubric[pid] = m.group(1) if m else None
        prev = body.get("previous_response_id")
        if prev and prev in self.sessions:
            session = self.sessions[prev]
            ids = ids or list(session["ids"])
            for pid in ids:
                rubric[pid] = rubric.get(pid) or session["rubric"].get(pid)
        stage = "classify" if "分类合同" in text else (re.search(r"本次仅判断(D\d{1,2})", text) or [None, None])[1]
        if stage is None and "一次返回所有指定维度" in text:
            stage = "art_all"  # CP17：默认 Hybrid 的 scoring_art_v21.request_all 一次性多维合同
        return ids, {pid: (rubric.get(pid) or "portrait") for pid in ids}, stage, prev

    @staticmethod
    def _art_rows(body):
        """CP17：解析 request_all 提示中的 manifest 与「检查项及固定权重」，按应用合同为每张照片生成一行。"""
        from pic_selecter import scoring_art_v21 as art
        texts = []
        for m in body.get("messages", []):
            content = m.get("content")
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                texts += [part.get("text", "") for part in content if isinstance(part, dict)]
        prompt = "\n".join(texts)
        manifest = json.loads(prompt.split("manifest：", 1)[1].split("\n最后核对", 1)[0])
        dims = list(json.loads(prompt.split("检查项及固定权重：", 1)[1].split("\n题材解释：", 1)[0]))
        rows = []
        for entry in manifest:
            rows.append(dict(photo_id=entry["photo_id"], rubric_id=entry.get("rubric_id") or entry.get("profile_id") or "general",
                             index=entry.get("index", 1), genre_fit=dict(status="consistent", reason=""), issues=[],
                             dimensions={d: dict(visibility="adequate", evidence=dict(region="center", description="中央主体与背景层次清楚"),
                                                 strengths=[dict(criterion="Q1", impact="主体位置给出清楚的观看落点")], weaknesses=[],
                                                 absence_reason="本维未发现明确缺陷",
                                                 checks={k: dict(score=6, reason="可见关系基本成立但普通") for k in art.KEYS}) for d in dims}))
        return rows, dims

    def reply(self, path, body):
        """返回 (HTTP 状态, JSON 体)。"""
        from test_v42 import classification, observation
        from pic_selecter import scoring_contracts_v42 as contract
        arrived_at, arrived_mono = time.time(), time.monotonic()
        turn_blocked = self._turnstile(arrived_mono)
        with self.lock:
            if self.block_when is not None and self.block_when():
                self.gate.clear()
            was_blocked = turn_blocked or not self.gate.is_set()
            if was_blocked and not self.blocked.is_set():
                self.blocked_mono = arrived_mono
                self.blocked.set()
        self.arrived.set()
        self.gate.wait(60)
        ids, rubric, stage, prev = self._parse(body)
        import hashlib
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True)
        entry = {"t": time.time(), "arrived_at": arrived_at, "arrived_mono": arrived_mono, "was_blocked": was_blocked, "endpoint": path, "stage": stage, "ids": ids, "previous_response_id": prev, "status": 200, "error": None,
                 "body_sha": hashlib.sha256(raw.encode()).hexdigest()[:16],
                 "review": bool(re.search(r"独立复核|盲审|复核轮|blind", raw))}
        with self.lock:
            if self.fail_times > 0:
                self.fail_times -= 1
                entry.update(status=500, error="回环服务：模拟失败一次")
                self.log.append(entry)
                return 500, {"error": {"message": entry["error"]}}
        if not ids:
            entry.update(status=400, error="请求中找不到已知合成照片 ID")
        elif stage is None:
            entry.update(status=400, error="无法判断请求阶段（分类／逐维）")
        if entry["status"] != 200:
            with self.lock:
                self.log.append(entry)
            return 400, {"error": {"message": entry["error"]}}
        if stage == "art_all":
            try:
                results, art_dims = self._art_rows(body)
                entry["dims"] = art_dims
            except Exception as exc:  # noqa: BLE001
                entry.update(status=400, error=f"无法解析一次性多维请求：{exc}")
                with self.lock:
                    self.log.append(entry)
                return 400, {"error": {"message": entry["error"]}}
        else:
            results = [classification(pid) for pid in ids] if stage == "classify" else [observation(pid, rubric[pid], dimension=stage) for pid in ids]
        payload = {"results": results}
        try:  # 用应用自己的合同校验回包
            if stage not in {"classify", "art_all"}:   # art_all 由应用 request_all 自身逐张逐维校验
                contract.observations(payload, rubric, stage)
        except Exception as exc:  # noqa: BLE001
            entry["error"] = f"回包校验失败：{exc}"
        text = json.dumps(payload, ensure_ascii=False)
        usage = {"prompt_tokens": 900, "completion_tokens": 120, "total_tokens": 1020}
        if path.endswith("/responses"):
            rid = "resp_" + uuid.uuid4().hex
            with self.lock:
                self.sessions[rid] = {"ids": ids, "rubric": rubric}
            entry["response_id"] = rid
            out = {"id": rid, "object": "response", "created_at": int(time.time()), "status": "completed", "model": body.get("model"),
                   "output": [{"type": "message", "id": "msg_" + uuid.uuid4().hex, "status": "completed", "role": "assistant",
                               "content": [{"type": "output_text", "text": text, "annotations": []}]}],
                   "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
                   "usage": {"input_tokens": 900, "output_tokens": 120, "total_tokens": 1020}}
        else:
            out = {"id": "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion", "created": int(time.time()), "model": body.get("model"),
                   "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}], "usage": usage}
        with self.lock:
            self.log.append(entry)
        return 200, out

    def excess_requests(self):
        """超出 v42 协议需要的成功请求数。协议：每张照片题材识别 1 次；每个维度首轮 1 次＋独立复核 1 次（复核与首轮请求体相同，
        按设计不带旧答案）。因此按（阶段, 照片集）计：classify ≤1，逐维 ≤2；空 ID／空阶段的请求单独计数（invalid），不算重复。"""
        from collections import Counter
        ok = [e for e in self.log if e["status"] == 200 and e["ids"] and e["stage"]]
        counts = Counter((e["stage"], tuple(e["ids"])) for e in ok)
        excess = sum(max(0, n - (1 if stage in {"classify", "art_all"} else 2)) for (stage, _), n in counts.items())
        invalid = sum(1 for e in self.log if e["status"] == 400)
        return {"excess": excess, "invalid": invalid, "successful": len(ok)}


class FakeOpenAIClient:
    """离线协议测试用：把真实构造的 SDK 参数交给 LoopbackLLM，返回与 openai SDK 对象同名属性的结果。"""
    def __init__(self, llm):
        from types import SimpleNamespace as N
        def chat(**kw):
            status, body = llm.reply("/v1/chat/completions", kw)
            if status != 200:
                raise RuntimeError(body["error"]["message"])
            c = body["choices"][0]
            return N(id=body["id"], usage=N(**body["usage"]), choices=[N(message=N(content=c["message"]["content"]), finish_reason=c["finish_reason"])])
        def responses(**kw):
            status, body = llm.reply("/v1/responses", kw)
            if status != 200:
                raise RuntimeError(body["error"]["message"])
            text = body["output"][0]["content"][0]["text"]
            return N(id=body["id"], status=body["status"], output_text=text, usage=N(**body["usage"]),
                     output=[N(type="message", content=[N(type="output_text", text=text)])])
        self.chat = N(completions=N(create=chat))
        self.responses = N(create=responses)
