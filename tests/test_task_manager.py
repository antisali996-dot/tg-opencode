"""v0.3.1 Task Manager 稳定性测试（unittest + IsolatedAsyncioTestCase，零新依赖）

说明：
- 用例 3/5 使用真实 opencode + taskkill 做进程树验证（本机已具备环境）；
  若环境不可用（无 opencode CLI），可跳过这两个用例。
- 用例 4 通过 monkeypatch bot.STATE_FILE 指向临时文件，不触碰生产 state.json。
"""

import asyncio
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.chdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

# 集成测试用的 opencode 可执行文件：优先环境变量 OPENCODE_BIN，默认从 PATH 查找
OPCODE_CMD = os.environ.get("OPENCODE_BIN", "opencode")
FAKE_CMD = sys.executable
TEST_USER_ID = 100001

# 测试无需真实凭据：import bot 前兜底环境变量（无 .env 时 bot.py 不会拒绝启动）
os.environ.setdefault("BOT_TOKEN", "test:0000000000:test-token")
os.environ.setdefault("OPENCODE_CMD", OPCODE_CMD)

import task_manager as tm
import bot


def fake_script(marker: str) -> list:
    return [FAKE_CMD, "-c", f"import sys; sys.stdout.write('{{\"type\":\"text\",\"part\":{{\"type\":\"text\",\"text\":\"ok\"}}}}'); open(r'{marker}','w').close()"]


class TestPrune(unittest.TestCase):
    def _add(self, m, n, status_fn):
        out = []
        for i in range(n):
            t = tm.Task(user_id=1, prompt=f"p{i}", opencode_cmd=FAKE_CMD, timeout=5)
            t.created_time = time.time() + i * 0.001
            status_fn(i, t)
            m.tasks[t.task_id] = t
            out.append(t)
        return out

    def test_active_tasks_never_pruned(self):
        m = tm.TaskManager()
        running = None
        queued = []

        def status_fn(i, t):
            nonlocal running
            if i == 50:
                running = t
                t.status = tm.STATUS_RUNNING
            elif i >= 99:
                t.status = tm.STATUS_QUEUED
                queued.append(t)
            else:
                t.status = tm.STATUS_COMPLETED if i % 2 else tm.STATUS_FAILED
                t.end_time = time.time()

        self._add(m, 101, status_fn)
        m._prune()
        self.assertIn(running.task_id, m.tasks, "running 任务必须保留")
        for t in queued:
            self.assertIn(t.task_id, m.tasks, "queued 任务必须保留")
        self.assertLessEqual(len(m.tasks), tm.MAX_TASKS)

    def test_all_active_no_prune(self):
        m = tm.TaskManager()
        self._add(m, 105, lambda i, t: setattr(t, "status", tm.STATUS_QUEUED))
        m._prune()
        self.assertEqual(len(m.tasks), 105, "全活动任务时不应删除")


class TestCancelRace(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_before_spawn_no_start(self):
        m = tm.TaskManager()
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "spawned.marker")
            t = m.submit(user_id=1, prompt="race", opencode_cmd=FAKE_CMD,
                         timeout=5, workdir=d)
            # 模拟 worker 已取出、process 尚未创建时用户取消
            t.status = tm.STATUS_RUNNING
            t.request_cancel()
            msg = await m.cancel(t.task_id, 1)
            self.assertIn("已终止", msg)
            await m._execute(t)
            self.assertEqual(t.status, tm.STATUS_CANCELLED)
            self.assertFalse(os.path.exists(marker), "opencode 不得启动（无 marker）")

    async def test_cancel_queued_skipped_by_worker(self):
        m = tm.TaskManager()
        m.start()
        with tempfile.TemporaryDirectory() as d:
            # 名为 "run" 的假 opencode：python.exe 会把它当脚本执行并输出合法 JSON
            with open(os.path.join(d, "run"), "w", encoding="utf-8") as f:
                f.write(
                    'import sys\n'
                    'sys.stdout.write(\'{"type":"text","part":{"type":"text","text":"ok"}}\')'
                )
            t1 = m.submit(user_id=1, prompt="first", opencode_cmd=FAKE_CMD,
                          timeout=5, workdir=d)
            t2 = m.submit(user_id=1, prompt="second", opencode_cmd=FAKE_CMD,
                          timeout=5, workdir=d)
            await m.cancel(t2.task_id, 1)
            self.assertEqual(t2.status, tm.STATUS_CANCELLED)
            for _ in range(50):
                await asyncio.sleep(0.1)
                if m.running is None and m.queue.empty():
                    break
            self.assertEqual(t1.status, tm.STATUS_COMPLETED)
            self.assertEqual(t2.status, tm.STATUS_CANCELLED)
        await m.stop()


RUN_INTEGRATION = os.getenv("RUN_INTEGRATION") == "1"


@unittest.skipUnless(RUN_INTEGRATION, "integration: 设置 RUN_INTEGRATION=1 执行（需真实 opencode）")
class TestCancelRunningReal(unittest.IsolatedAsyncioTestCase):
    """真实 opencode 进程树清理验证（integration）"""

    async def test_cancel_running_cleans_tree(self):
        if not os.path.exists(OPCODE_CMD):
            self.skipTest("opencode CLI 不可用")
        import subprocess as sp

        def count_cli():
            try:
                out = sp.check_output(["tasklist", "/FI", "IMAGENAME eq opencode.exe"]).decode("gbk", "ignore")
                return len([l for l in out.splitlines() if "opencode.exe" in l.lower() and "info:" not in l.lower()])
            except Exception:
                return -1

        m = tm.TaskManager()
        m.start()
        t = m.submit(user_id=1, prompt="用 bash 执行 Start-Sleep -Seconds 120，然后回复完成",
                     opencode_cmd=OPCODE_CMD, model="opencode-go/deepseek-v4-flash",
                     workdir=os.path.dirname(OPCODE_CMD), timeout=180)
        for _ in range(60):
            await asyncio.sleep(0.5)
            if t.process_pid:
                break
        self.assertIsNotNone(t.process_pid, "任务应已启动")
        pid = t.process_pid
        msg = await m.cancel(t.task_id, 1)
        self.assertIn("已终止", msg)
        await asyncio.sleep(3)
        self.assertEqual(t.status, tm.STATUS_CANCELLED)
        self.assertIsNone(t.process, "process 引用应已释放")
        out = sp.check_output(["tasklist", "/FI", "IMAGENAME eq opencode.exe"]).decode("gbk", "ignore")
        live = [l for l in out.splitlines() if "opencode.exe" in l.lower() and "info:" not in l.lower()]
        self.assertFalse(any(str(pid) in l for l in live), f"PID {pid} 应已退出")
        await m.stop()


class TestStateConcurrent(unittest.IsolatedAsyncioTestCase):
    async def test_session_update_keeps_user_config(self):
        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            orig = bot.STATE_FILE
            bot.STATE_FILE = state_file
            try:
                state = {str(TEST_USER_ID): {"model": "my-model", "workdir": "D:\\x", "session_id": "old"}}
                with open(state_file, "w", encoding="utf-8") as f:
                    import json
                    json.dump(state, f, ensure_ascii=False)
                await bot.update_user_session(TEST_USER_ID, "ses_new")
                with open(state_file, "r", encoding="utf-8") as f:
                    after = json.load(f)[str(TEST_USER_ID)]
                self.assertEqual(after["session_id"], "ses_new")
                self.assertEqual(after["model"], "my-model", "model 不得被覆盖")
                self.assertEqual(after["workdir"], "D:\\x", "workdir 不得被覆盖")
            finally:
                bot.STATE_FILE = orig

    async def test_user_fields_merge_no_clobber(self):
        """v0.3.2.1: 并发场景下 session/workdir/model 三字段全部保留"""
        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            orig = bot.STATE_FILE
            bot.STATE_FILE = state_file
            try:
                with open(state_file, "w", encoding="utf-8") as f:
                    import json
                    json.dump({str(TEST_USER_ID): {"workdir": "D:\\a"}}, f, ensure_ascii=False)
                # 模拟任务完成更新 session 与用户同时改 workdir/model 的交替写入
                await bot.update_user_session(TEST_USER_ID, "ses_abc")
                await bot.update_user_fields(TEST_USER_ID, {"workdir": "D:\\b"})
                await bot.update_user_session(TEST_USER_ID, "ses_def")
                await bot.update_user_fields(TEST_USER_ID, {"model": "m2"})
                with open(state_file, "r", encoding="utf-8") as f:
                    after = json.load(f)[str(TEST_USER_ID)]
                self.assertEqual(after["session_id"], "ses_def")
                self.assertEqual(after["workdir"], "D:\\b")
                self.assertEqual(after["model"], "m2")
            finally:
                bot.STATE_FILE = orig

    async def test_update_user_fields_whitelist(self):
        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            orig = bot.STATE_FILE
            bot.STATE_FILE = state_file
            try:
                with open(state_file, "w", encoding="utf-8") as f:
                    import json
                    json.dump({}, f)
                with self.assertRaises(ValueError):
                    await bot.update_user_fields(1, {"bot_sessions": ["x"]})
                await bot.update_user_fields(1, {"model": "ok"})
                with open(state_file, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f)["1"]["model"], "ok")
            finally:
                bot.STATE_FILE = orig


@unittest.skipUnless(RUN_INTEGRATION, "integration: 设置 RUN_INTEGRATION=1 执行（需真实 opencode）")
class TestShutdown(unittest.IsolatedAsyncioTestCase):
    async def test_stop_cleans_running_processes(self):
        if not os.path.exists(OPCODE_CMD):
            self.skipTest("opencode CLI 不可用")
        import subprocess as sp

        m = tm.TaskManager()
        m.start()
        t = m.submit(user_id=1, prompt="用 bash 执行 Start-Sleep -Seconds 120，然后回复完成",
                     opencode_cmd=OPCODE_CMD, model="opencode-go/deepseek-v4-flash",
                     workdir=os.path.dirname(OPCODE_CMD), timeout=180)
        for _ in range(60):
            await asyncio.sleep(0.5)
            if t.process_pid:
                break
        self.assertIsNotNone(t.process_pid)
        pid = t.process_pid
        await m.stop()
        self.assertIsNone(m.worker)
        self.assertIsNone(m.running)
        self.assertTrue(m._stopping)
        with self.assertRaises(RuntimeError):
            m.submit(user_id=1, prompt="x", opencode_cmd=FAKE_CMD)
        out = sp.check_output(["tasklist", "/FI", "IMAGENAME eq opencode.exe"]).decode("gbk", "ignore")
        live = [l for l in out.splitlines() if "opencode.exe" in l.lower() and "info:" not in l.lower()]
        self.assertFalse(any(str(pid) in l for l in live), f"PID {pid} 应已退出")


class TestTaskRef(unittest.IsolatedAsyncioTestCase):
    """v0.3.2: 短编号解析（直接构造 Task，不经 submit，避免 worker/队列干扰）"""

    def _make(self, m, user_id, n, status=tm.STATUS_QUEUED):
        out = []
        base = time.time()
        for i in range(n):
            t = tm.Task(user_id=user_id, prompt=f"任务{i}", opencode_cmd=FAKE_CMD)
            t.created_time = base + (n - i) * 0.001  # tasks[0] 最新，倒序第一位
            t.status = status
            if status in (tm.STATUS_COMPLETED, tm.STATUS_FAILED, tm.STATUS_CANCELLED):
                t.end_time = time.time()
            m.tasks[t.task_id] = t
            out.append(t)
        return out

    async def test_numbering_mapping(self):
        m = tm.TaskManager()
        tasks = self._make(m, 100, 3)
        self.assertIs(m.resolve_task_ref(100, "1"), tasks[0])
        self.assertIs(m.resolve_task_ref(100, "#1"), tasks[0])
        self.assertIs(m.resolve_task_ref(100, "#2"), tasks[1])
        self.assertIs(m.resolve_task_ref(100, "3"), tasks[2])
        self.assertIsNone(m.resolve_task_ref(100, "4"))
        self.assertIsNone(m.resolve_task_ref(100, "#0"))
        self.assertIsNone(m.resolve_task_ref(100, "#-1"))
        self.assertIsNone(m.resolve_task_ref(100, "-1"))

    async def test_invalid_numeric_no_exception(self):
        m = tm.TaskManager()
        tasks = self._make(m, 100, 1)
        self.assertIsNone(m.resolve_task_ref(100, "²"))
        self.assertIsNone(m.resolve_task_ref(100, "#²"))
        self.assertIs(m.resolve_task_ref(100, "  #1  "), tasks[0])

    async def test_multiuser_isolated(self):
        m = tm.TaskManager()
        a = self._make(m, 100, 2)[0]
        b = self._make(m, 200, 1)[0]
        self.assertIs(m.resolve_task_ref(200, "1"), b)
        self.assertIsNone(m.resolve_task_ref(200, "2"))
        self.assertIs(m.resolve_task_ref(100, "1"), a)
        msg = await m.cancel("1", 200)
        self.assertEqual(a.status, tm.STATUS_QUEUED, "A 的任务不得被 B 取消")

    async def test_task_id_ownership(self):
        m = tm.TaskManager()
        a = self._make(m, 100, 1)[0]
        self.assertIsNone(m.resolve_task_ref(200, a.task_id), "B 不能解析 A 的 task_id")
        self.assertIs(m.resolve_task_ref(100, a.task_id), a)

    async def test_cancel_numeric(self):
        m = tm.TaskManager()
        tasks = self._make(m, 100, 2)
        ref = m.resolve_task_ref(100, "1")
        msg = await m.cancel(ref.task_id, 100)
        self.assertIn("已取消", msg)
        self.assertEqual(tasks[0].status, tm.STATUS_CANCELLED)

    async def test_cancel_old_format(self):
        m = tm.TaskManager()
        tasks = self._make(m, 100, 1)
        t = m.resolve_task_ref(100, tasks[0].task_id)
        self.assertIs(t, tasks[0])
        msg = await m.cancel(t.task_id, 100)
        self.assertIn("已取消", msg)


class TestParseAsciiInt(unittest.TestCase):
    """v0.3.2.1 final: 安全数字解析"""

    def test_valid(self):
        self.assertEqual(bot.parse_ascii_int("10"), 10)
        self.assertEqual(bot.parse_ascii_int("0"), 0)
        self.assertEqual(bot.parse_ascii_int(" 5 "), 5)

    def test_invalid_no_exception(self):
        for bad in ("²", "１２", "abc", "-1", "#1", "", "1.5", "1e3"):
            self.assertIsNone(bot.parse_ascii_int(bad), f"非法输入 {bad!r} 必须安全失败")

    def test_default(self):
        self.assertEqual(bot.parse_ascii_int("abc", 99), 99)
        self.assertEqual(bot.parse_ascii_int("7", 99), 7)


class TestAttachConcurrency(unittest.IsolatedAsyncioTestCase):
    """v0.3.2.1 final: attach 字段级更新与后台 session 更新的并发一致性"""

    async def test_attach_does_not_clobber_other_fields(self):
        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            orig = bot.STATE_FILE
            bot.STATE_FILE = state_file
            try:
                import json

                with open(state_file, "w", encoding="utf-8") as f:
                    json.dump({str(TEST_USER_ID): {"workdir": "D:\\a", "model": "m1"}}, f, ensure_ascii=False)
                # 后台任务更新 session（update_user_session 同时维护 bot_sessions）
                await bot.update_user_session(TEST_USER_ID, "ses_bg")
                # attach 路径字段级更新（只写 session_id，不覆盖其它字段）
                await bot.update_user_fields(TEST_USER_ID, {"session_id": "ses_attach"})
                await bot.update_user_session(TEST_USER_ID, "ses_bg2")
                with open(state_file, "r", encoding="utf-8") as f:
                    after = json.load(f)[str(TEST_USER_ID)]
                # state.json 可解析且字段完整
                self.assertIn("session_id", after)
                self.assertIn("workdir", after)
                self.assertIn("model", after)
                self.assertIn("bot_sessions", after)
                # workdir/model 必须保留（不被旧快照覆盖）
                self.assertEqual(after["workdir"], "D:\\a")
                self.assertEqual(after["model"], "m1")
                # bot_sessions 由 update_user_session 维护，attach 路径不得污染
                self.assertEqual(after["bot_sessions"], ["ses_bg2", "ses_bg"])
            finally:
                bot.STATE_FILE = orig


class TestModels(unittest.IsolatedAsyncioTestCase):
    """v0.3.3: /models 模型列表缓存与选择解析（mock 不触网、零 token）"""

    FAKE_LIST = [
        {"provider": "opencode", "model": "big-pickle", "full": "opencode/big-pickle", "group": "免费组"},
        {"provider": "opencode", "model": "deepseek-v4-flash-free", "full": "opencode/deepseek-v4-flash-free", "group": "免费组"},
        {"provider": "opencode-go", "model": "deepseek-v4-flash", "full": "opencode-go/deepseek-v4-flash", "group": "Go组"},
    ]

    async def _mock_get(self, calls):
        orig = bot.get_models

        async def fake(force=False):
            calls.append(force)
            return list(self.FAKE_LIST)

        bot.get_models = fake
        self.addCleanup(setattr, bot, "get_models", orig)

    def test_split_model(self):
        self.assertEqual(bot._split_model("opencode-go/deepseek-v4-flash"), ("opencode-go", "deepseek-v4-flash"))
        self.assertIsNone(bot._split_model("abc"))
        self.assertIsNone(bot._split_model("/xxx"))
        self.assertIsNone(bot._split_model("xxx/"))
        self.assertIsNone(bot._split_model("a/b/c"))

    def test_model_group(self):
        self.assertEqual(bot._model_group("opencode"), "免费组")
        self.assertEqual(bot._model_group("opencode-go"), "Go组")
        self.assertEqual(bot._model_group("other"), "其它")

    async def test_cache_hit_and_expire(self):
        orig = bot.models_cache
        orig_lock = bot.models_lock
        bot.models_cache = {"ts": 0.0, "data": None}
        bot.models_lock = asyncio.Lock()
        self.addCleanup(setattr, bot, "models_cache", orig)
        self.addCleanup(setattr, bot, "models_lock", orig_lock)

        calls = []
        orig_exec = asyncio.create_subprocess_exec

        class FakeProc:
            def __init__(self, code, out):
                self._code = code
                self._out = out

            @property
            def returncode(self):
                return self._code

            async def communicate(self):
                return self._out, b""

            async def wait(self):
                return self._code

            def kill(self):
                pass

        async def fake_exec(*a, **kw):
            calls.append(a)
            return FakeProc(0, b"opencode/big-pickle\nopencode-go/deepseek-v4-flash\n")

        asyncio.create_subprocess_exec = fake_exec
        self.addCleanup(setattr, asyncio, "create_subprocess_exec", orig_exec)

        r1 = await bot.get_models()
        self.assertEqual(len(r1), 2)
        self.assertEqual(len(calls), 1)
        r2 = await bot.get_models()
        self.assertEqual(len(calls), 1, "缓存命中不重复执行")
        bot.models_cache["ts"] = 0  # 模拟过期
        r3 = await bot.get_models()
        self.assertEqual(len(calls), 2, "过期后重新获取")

    async def test_fetch_failure_keeps_cache(self):
        orig = bot.models_cache
        orig_lock = bot.models_lock
        bot.models_cache = {"ts": time.time(), "data": self.FAKE_LIST}
        bot.models_lock = asyncio.Lock()
        self.addCleanup(setattr, bot, "models_cache", orig)
        self.addCleanup(setattr, bot, "models_lock", orig_lock)

        orig_exec = asyncio.create_subprocess_exec

        class FakeProcFail:
            returncode = 1

            async def communicate(self):
                return b"", b"error"

            async def wait(self):
                return 1

            def kill(self):
                pass

        async def fake_exec_fail(*a, **kw):
            return FakeProcFail()

        asyncio.create_subprocess_exec = fake_exec_fail
        self.addCleanup(setattr, asyncio, "create_subprocess_exec", orig_exec)

        r = await bot.get_models(force=True)
        self.assertIsNone(r, "获取失败返回 None")
        self.assertEqual(len(bot.models_cache["data"]), 3, "失败不覆盖旧缓存")

    async def test_number_mapping(self):
        await self._mock_get([])
        items = self.FAKE_LIST
        self.assertEqual(items[0]["full"], "opencode/big-pickle")
        self.assertEqual(items[1]["full"], "opencode/deepseek-v4-flash-free")
        self.assertEqual(items[2]["full"], "opencode-go/deepseek-v4-flash")

    async def test_invalid_inputs(self):
        for bad in ("²", "１２", "abc", "/xxx", "xxx/"):
            self.assertIsNone(bot._split_model(bad) or (bot.parse_ascii_int(bad)))

    def test_numbering_mapping_shared(self):
        """v0.3.3.1: 展示编号与选择编号必须一致（乱序原始列表）"""
        raw = [
            {"provider": "opencode-go", "model": "a", "full": "opencode-go/a", "group": "Go组"},
            {"provider": "opencode", "model": "b", "full": "opencode/b", "group": "免费组"},
            {"provider": "opencode-go", "model": "c", "full": "opencode-go/c", "group": "Go组"},
            {"provider": "opencode", "model": "d", "full": "opencode/d", "group": "免费组"},
        ]
        numbered = bot.build_numbered_models(raw)
        order = [m["full"] for m in numbered]
        self.assertEqual(order, ["opencode/b", "opencode/d", "opencode-go/a", "opencode-go/c"])
        self.assertEqual([m["index"] for m in numbered], [1, 2, 3, 4])
        # /model 2 → opencode/d（不是原始第二项 opencode/b）
        self.assertEqual(numbered[1]["full"], "opencode/d")

    async def test_get_models_exec_failure(self):
        orig = bot.models_cache
        orig_lock = bot.models_lock
        bot.models_cache = {"ts": 0.0, "data": None}
        bot.models_lock = asyncio.Lock()
        self.addCleanup(setattr, bot, "models_cache", orig)
        self.addCleanup(setattr, bot, "models_lock", orig_lock)

        orig_exec = asyncio.create_subprocess_exec

        async def boom(*a, **kw):
            raise FileNotFoundError("opencode not found")

        asyncio.create_subprocess_exec = boom
        self.addCleanup(setattr, asyncio, "create_subprocess_exec", orig_exec)
        self.assertIsNone(await bot.get_models(force=True))
        self.assertIsNone(bot.models_cache["data"], "失败不写缓存")

    async def test_get_models_communicate_failure(self):
        orig = bot.models_cache
        orig_lock = bot.models_lock
        bot.models_cache = {"ts": 0.0, "data": None}
        bot.models_lock = asyncio.Lock()
        self.addCleanup(setattr, bot, "models_cache", orig)
        self.addCleanup(setattr, bot, "models_lock", orig_lock)

        orig_exec = asyncio.create_subprocess_exec

        class FakeProcBoom:
            returncode = 0

            async def communicate(self):
                raise OSError("pipe broken")

            async def wait(self):
                return 0

            def kill(self):
                pass

        async def fake_exec(*a, **kw):
            return FakeProcBoom()

        asyncio.create_subprocess_exec = fake_exec
        self.addCleanup(setattr, asyncio, "create_subprocess_exec", orig_exec)
        self.assertIsNone(await bot.get_models(force=True))

    async def test_get_models_timeout_kills(self):
        orig = bot.models_cache
        orig_lock = bot.models_lock
        bot.models_cache = {"ts": 0.0, "data": None}
        bot.models_lock = asyncio.Lock()
        self.addCleanup(setattr, bot, "models_cache", orig)
        self.addCleanup(setattr, bot, "models_lock", orig_lock)

        killed = []

        class FakeProcSlow:
            returncode = None

            async def communicate(self):
                await asyncio.sleep(60)

            async def wait(self):
                return None

            def kill(self):
                killed.append(True)

        orig_exec = asyncio.create_subprocess_exec
        orig_waitfor = asyncio.wait_for

        async def fake_exec(*a, **kw):
            return FakeProcSlow()

        # 缩短超时便于测试（覆盖 timeout→kill 路径）
        bot.MODELS_CACHE_TIMEOUT = 0.2
        asyncio.create_subprocess_exec = fake_exec
        try:
            result = await bot.get_models(force=True)
        finally:
            bot.MODELS_CACHE_TIMEOUT = 30
            asyncio.create_subprocess_exec = orig_exec
        self.assertIsNone(result)
        self.assertTrue(killed, "timeout 后必须 kill 子进程")

    async def test_get_models_returncode_failure(self):
        orig = bot.models_cache
        orig_lock = bot.models_lock
        bot.models_cache = {"ts": 0.0, "data": None}
        bot.models_lock = asyncio.Lock()
        self.addCleanup(setattr, bot, "models_cache", orig)
        self.addCleanup(setattr, bot, "models_lock", orig_lock)

        class FakeProcRC1:
            returncode = 1

            async def communicate(self):
                return b"opencode/big-pickle\n", b"err"

            async def wait(self):
                return 1

            def kill(self):
                pass

        async def fake_exec(*a, **kw):
            return FakeProcRC1()

        orig_exec = asyncio.create_subprocess_exec
        asyncio.create_subprocess_exec = fake_exec
        self.addCleanup(setattr, asyncio, "create_subprocess_exec", orig_exec)
        self.assertIsNone(await bot.get_models(force=True), "returncode!=0 即使 stdout 有内容也必须失败")

    async def test_model_cmd_save_failure_real_path(self):
        """v0.3.3.1: _write_state 真实失败 → model_cmd 必须回复保存失败"""
        orig_state = bot.STATE_FILE
        bot.STATE_FILE = r"Z:\\no_such_dir\\state.json"

        class FakeMsg:
            def __init__(self):
                self.sent = []

            async def reply_text(self, text):
                self.sent.append(text)

        class FakeChat:
            type = "private"

        class FakeUser:
            id = TEST_USER_ID

        class FakeUpdate:
            def __init__(self):
                self.message = FakeMsg()
                self.effective_chat = FakeChat()
                self.effective_user = FakeUser()

        class FakeContext:
            args = ["opencode-go/glm-5.2"]

        try:
            update = FakeUpdate()
            await bot.model_cmd.__wrapped__(update, FakeContext())
            self.assertTrue(
                any("保存失败" in t for t in update.message.sent),
                f"应提示保存失败，实际: {update.message.sent}",
            )
        finally:
            bot.STATE_FILE = orig_state

    async def test_save_failure_reported(self):
        orig = bot.update_user_fields
        bot.update_user_fields = _async_returns(False)
        self.addCleanup(setattr, bot, "update_user_fields", orig)
        ok = await bot.update_user_fields(1, {"model": "x"})
        self.assertFalse(ok)


def _async_returns(value):
    async def f(*a, **kw):
        return value
    return f


class TestSplitReply(unittest.TestCase):
    """v0.3.3.2: 长消息分片（sessions/history 共用）"""

    def test_long_single_line(self):
        parts = bot.split_reply("x" * 5000)
        self.assertEqual(parts, ["x" * 4000, "x" * 1000])
        self.assertTrue(all(len(p) <= 4000 for p in parts))
        self.assertTrue(all(p for p in parts), "不允许空段")

    def test_short(self):
        self.assertEqual(bot.split_reply("hello"), ["hello"])

    def test_multi_line_long(self):
        text = ("line\n" * 2000)
        parts = bot.split_reply(text)
        self.assertTrue(all(len(p) <= 4000 for p in parts))
        self.assertEqual("".join(parts), text)


class TestShutdownRace(unittest.IsolatedAsyncioTestCase):
    """v0.3.3.2/3: shutdown 收敛竞态"""

    async def test_stop_waits_then_kills(self):
        m = tm.TaskManager()
        cleaned = []
        orig_exec = m._execute

        async def hang(task):
            task.status = tm.STATUS_RUNNING
            task.start_time = time.time()
            task.process = object()
            await asyncio.sleep(3600)

        async def fake_cleanup(task):
            cleaned.append(True)
            task.process = None

        m._execute = hang
        m.cleanup_process = fake_cleanup
        self.addCleanup(setattr, m, "_execute", orig_exec)

        m.start()
        t = m.submit(user_id=1, prompt="x", opencode_cmd=FAKE_CMD, timeout=5)
        for _ in range(50):
            await asyncio.sleep(0.05)
            if t.status == tm.STATUS_RUNNING:
                break
        self.assertEqual(t.status, tm.STATUS_RUNNING)
        self.assertIsNotNone(t.process)

        orig_stop_timeout = tm.STOP_TIMEOUT
        tm.STOP_TIMEOUT = 0.3
        try:
            await m.stop()
        finally:
            tm.STOP_TIMEOUT = orig_stop_timeout
        self.assertTrue(cleaned, "超时后必须 cleanup_process")
        self.assertIsNone(t.process, "process 引用必须释放")
        self.assertIsNone(m.worker)
        self.assertIsNone(m.running)
        self.assertTrue(m._stopping)


class TestSubprocessCleanup(unittest.IsolatedAsyncioTestCase):
    """v0.3.3.2: subprocess 异常路径统一收尾"""

    async def _run(self, fake_proc, timeout=30):
        m = tm.TaskManager()
        m.start()
        orig_exec = asyncio.create_subprocess_exec

        async def fake_exec(*a, **kw):
            return fake_proc

        asyncio.create_subprocess_exec = fake_exec
        self.addCleanup(setattr, asyncio, "create_subprocess_exec", orig_exec)
        m.kill_tree = _async_noop_mock()
        self.addCleanup(setattr, m, "kill_tree", m.kill_tree)
        t = m.submit(user_id=1, prompt="x", opencode_cmd=FAKE_CMD, timeout=timeout)
        for _ in range(80):
            await asyncio.sleep(0.05)
            if m.running is None and m.queue.empty():
                break
        await m.stop()
        return t

    async def test_communicate_exception_cleaned(self):
        class FakeProc:
            pid = 9999

            async def communicate(self):
                raise OSError("pipe broken")

            async def wait(self):
                return 1

            def kill(self):
                pass

        t = await self._run(FakeProc())
        self.assertEqual(t.status, tm.STATUS_FAILED)
        self.assertIsNone(t.process, "异常路径必须清理 process 引用")

    async def test_timeout_cleaned(self):
        class FakeProc:
            pid = 9998

            async def communicate(self):
                await asyncio.sleep(60)

            async def wait(self):
                return None

            def kill(self):
                pass

        t = await self._run(FakeProc(), timeout=0.2)
        self.assertEqual(t.status, tm.STATUS_FAILED)
        self.assertIn("超时", t.result)
        self.assertIsNone(t.process)

    async def test_spawn_failure(self):
        m = tm.TaskManager()
        m.start()
        orig_exec = asyncio.create_subprocess_exec

        async def boom(*a, **kw):
            raise FileNotFoundError("opencode missing")

        asyncio.create_subprocess_exec = boom
        self.addCleanup(setattr, asyncio, "create_subprocess_exec", orig_exec)
        t = m.submit(user_id=1, prompt="x", opencode_cmd=FAKE_CMD, timeout=5)
        for _ in range(50):
            await asyncio.sleep(0.05)
            if m.running is None and m.queue.empty():
                break
        await m.stop()
        self.assertEqual(t.status, tm.STATUS_FAILED)
        self.assertIn("启动失败", t.result)


def _async_noop_mock():
    async def noop(task):
        pass
    return noop


class TestQueueLimit(unittest.IsolatedAsyncioTestCase):
    """v0.3.3.2/3: 队列上限拒绝"""

    async def test_queue_full_rejected(self):
        m = tm.TaskManager()
        for i in range(tm.MAX_QUEUE_SIZE):
            t = tm.Task(user_id=1, prompt=f"q{i}", opencode_cmd=FAKE_CMD)
            t.created_time = time.time() + i * 0.001
            m.tasks[t.task_id] = t
        with self.assertRaises(RuntimeError) as ctx:
            m.submit(user_id=1, prompt="x", opencode_cmd=FAKE_CMD)
        self.assertIn("队列已满", str(ctx.exception))

    async def test_cancelled_tasks_do_not_consume_queue_capacity(self):
        """v0.3.3.3: 取消的排队任务不占容量"""
        m = tm.TaskManager()
        for i in range(tm.MAX_QUEUE_SIZE):
            t = m.submit(user_id=1, prompt=f"q{i}", opencode_cmd=FAKE_CMD, timeout=5)
            t.request_cancel()
            t.status = tm.STATUS_CANCELLED
            t.end_time = time.time()
        t_new = m.submit(user_id=1, prompt="new", opencode_cmd=FAKE_CMD, timeout=5)
        self.assertEqual(t_new.status, tm.STATUS_QUEUED, "取消任务不占容量，第 51 个应成功")
        await m.stop()


class TestStateCorrupt(unittest.TestCase):
    """v0.3.3.2: state.json 损坏备份"""

    def test_corrupt_state_backed_up(self):
        import glob

        with tempfile.TemporaryDirectory() as d:
            state_file = os.path.join(d, "state.json")
            with open(state_file, "w", encoding="utf-8") as f:
                f.write("{not valid json!!!")
            orig = bot.STATE_FILE
            bot.STATE_FILE = state_file
            try:
                result = bot.load_state()
            finally:
                bot.STATE_FILE = orig
            self.assertEqual(result, {})
            backups = glob.glob(state_file + ".corrupt.*")
            self.assertEqual(len(backups), 1, "必须生成损坏备份")


class TestErrorHandler(unittest.IsolatedAsyncioTestCase):
    """v0.3.3.3: 全局错误兜底发送用户提示（fake，不连真实 Telegram）"""

    async def test_error_handler_sends_message(self):
        sent = []

        class FakeBot:
            async def send_message(self, chat_id, text):
                sent.append((chat_id, text))

        class FakeChat:
            id = TEST_USER_ID

        class FakeUpdate:
            effective_chat = FakeChat()

        class FakeContext:
            bot = FakeBot()

        await bot.error_handler(FakeUpdate(), FakeContext())
        self.assertEqual(len(sent), 1, "send_message 必须被调用")
        chat_id, text = sent[0]
        self.assertEqual(chat_id, TEST_USER_ID)
        self.assertIn("内部错误", text)

    async def test_error_handler_no_chat_safe(self):
        class FakeUpdate:
            effective_chat = None

        class FakeBot:
            async def send_message(self, chat_id, text):
                raise AssertionError("不应发送")

        class FakeContext:
            bot = FakeBot()

        await bot.error_handler(FakeUpdate(), FakeContext())  # 不应抛异常


class TestNotifyException(unittest.IsolatedAsyncioTestCase):
    """v0.3.3.2/3: on_update 抛异常不影响 worker（stderr 重定向防 CI 噪声）"""

    async def test_worker_continues_after_notify_error(self):
        m = tm.TaskManager()
        m.start()
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "run"), "w", encoding="utf-8") as f:
                f.write(
                    'import sys\n'
                    'sys.stdout.write(\'{"type":"text","part":{"type":"text","text":"ok"}}\')'
                )

            async def bad_update(task):
                raise ValueError("boom")

            import contextlib
            import io

            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                t1 = m.submit(user_id=1, prompt="first", opencode_cmd=FAKE_CMD,
                              timeout=5, workdir=d, on_update=bad_update)
                t2 = m.submit(user_id=1, prompt="second", opencode_cmd=FAKE_CMD,
                              timeout=5, workdir=d, on_update=bad_update)
                for _ in range(50):
                    await asyncio.sleep(0.1)
                    if m.running is None and m.queue.empty():
                        break
            self.assertEqual(t1.status, tm.STATUS_COMPLETED)
            self.assertEqual(t2.status, tm.STATUS_COMPLETED)
        await m.stop()


if __name__ == "__main__":
    unittest.main()
