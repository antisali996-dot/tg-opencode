"""v0.3 Task Manager — 单 worker 串行任务队列（纯 asyncio，无 Telegram 依赖）

状态机: queued -> running -> completed / failed / cancelled
任务表保存在内存（重启丢失），不落盘。
"""

import asyncio
import json
import sys
import time
import traceback
import uuid

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

MAX_TASKS = 100
MAX_QUEUE_SIZE = 50
KILL_TIMEOUT = 10
TASKKILL_TIMEOUT = 15
STOP_TIMEOUT = 10


class Task:
    def __init__(
        self,
        user_id,
        prompt,
        opencode_cmd,
        session_id=None,
        model=None,
        workdir=None,
        timeout=600,
        on_update=None,
    ):
        self.task_id = "t_" + uuid.uuid4().hex[:8]
        self.user_id = user_id
        self.status = STATUS_QUEUED
        self.prompt = prompt
        self.opencode_cmd = opencode_cmd
        self.session_id = session_id
        self.new_session = None
        self.model = model
        self.workdir = workdir
        self.timeout = timeout
        self.created_time = time.time()
        self.start_time = None
        self.end_time = None
        self.process = None
        self.process_pid = None
        self.result = None
        self.cancel_requested = False
        self.cancel_event = asyncio.Event()
        self.on_update = on_update

    def request_cancel(self) -> None:
        """置取消标记（cancel_requested 与 cancel_event 保持同步）"""
        self.cancel_requested = True
        self.cancel_event.set()

    def is_cancelled(self) -> bool:
        return self.status == STATUS_CANCELLED or self.cancel_event.is_set()

    def describe(self) -> str:
        return self.prompt.replace("\n", " ")[:30]

    def elapsed(self) -> float:
        if self.end_time:
            return self.end_time - self.start_time if self.start_time else 0
        if self.start_time:
            return time.time() - self.start_time
        return 0

    async def notify(self) -> None:
        if self.on_update:
            try:
                await self.on_update(self)
            except Exception:
                traceback.print_exc(file=sys.stderr)


class TaskManager:
    def __init__(self):
        # 容量由 submit() 的 queued 状态统计控制（asyncio.Queue 不设 maxsize，
        # 取消的任务仍在队列中直到 worker 取出，不参与容量判断）
        self.queue = asyncio.Queue()
        self.worker = None
        self.tasks = {}
        self.running = None
        self._stopping = False

    def start(self) -> None:
        if self.worker is None or self.worker.done():
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                self.worker = None
                return
            self.worker = asyncio.create_task(self._worker_loop())

    async def stop(self) -> None:
        """停止接收新任务 -> 排队任务置 cancelled -> running request_cancel
        -> 等待 worker 收敛（队列空且无 running，有限超时）
        -> 超时才 kill_tree -> 最后 cancel 空闲 worker"""
        self._stopping = True
        for t in list(self.tasks.values()):
            if t.status == STATUS_QUEUED:
                t.request_cancel()
                t.status = STATUS_CANCELLED
                t.end_time = time.time()
        running = [t for t in list(self.tasks.values()) if t.status == STATUS_RUNNING]
        for t in running:
            t.request_cancel()
        if self.worker:
            deadline = time.time() + STOP_TIMEOUT
            while time.time() < deadline:
                if self.running is None and self.queue.empty():
                    break
                await asyncio.sleep(0.05)
            if self.running is not None:
                for t in running:
                    await self.cleanup_process(t)
            self.worker.cancel()
            try:
                await self.worker
            except asyncio.CancelledError:
                pass
        self.worker = None
        self.running = None

    def submit(self, user_id: int, prompt: str, **kw) -> Task:
        if self._stopping:
            raise RuntimeError("TaskManager 已停止，拒绝新任务")
        active_queued = sum(
            1 for t in self.tasks.values() if t.status == STATUS_QUEUED
        )
        if active_queued >= MAX_QUEUE_SIZE:
            raise RuntimeError("任务队列已满，请稍后再试")
        task = Task(user_id, prompt, **kw)
        self.tasks[task.task_id] = task
        self._prune()
        self.queue.put_nowait(task)
        self.start()
        return task

    def _prune(self) -> None:
        if len(self.tasks) <= MAX_TASKS:
            return
        terminal = [
            t
            for t in self.tasks.values()
            if t.status in (STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED)
        ]
        terminal.sort(key=lambda t: t.created_time)
        for t in terminal:
            if len(self.tasks) <= MAX_TASKS:
                break
            del self.tasks[t.task_id]

    def get(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    def list_tasks(self, user_id: int, limit: int = 20) -> list[Task]:
        mine = [t for t in self.tasks.values() if t.user_id == user_id]
        mine.sort(key=lambda t: t.created_time, reverse=True)
        return mine[:limit]

    def resolve_task_ref(self, user_id: int, ref: str) -> Task | None:
        """v0.3.2.1: 支持 t_xxxxx / 1 / #1；仅解析当前用户的任务"""
        ref = ref.strip()
        if ref.startswith("#"):
            ref = ref[1:]
        if ref.isascii() and ref.isdigit():
            n = int(ref)
            if n < 1:
                return None
            mine = self.list_tasks(user_id, limit=50)
            return mine[n - 1] if n <= len(mine) else None
        t = self.get(ref)
        if t is not None and t.user_id != user_id:
            return None
        return t

    async def cancel(self, task_id: str, user_id: int) -> str:
        task = self.tasks.get(task_id)
        if not task or task.user_id != user_id:
            return "任务不存在或无权取消。"
        if task.status == STATUS_QUEUED:
            task.request_cancel()
            task.status = STATUS_CANCELLED
            task.end_time = time.time()
            await task.notify()
            return f"已取消排队任务 {task_id}。"
        if task.status == STATUS_RUNNING:
            task.request_cancel()
            if task.process is not None:
                await self.kill_tree(task)
            return f"已终止运行中任务 {task_id}。"
        return f"任务已结束（{task.status}），无需取消。"

    async def kill_tree(self, task: Task) -> None:
        """Windows 递归终止进程树（异步，不阻塞事件循环）；
        先校验 PID 属于当前 Task 且进程仍存活（防 PID 复用误杀）。
        不在此二次 communicate：管道读取由 worker 的 communicate 负责，
        进程树被杀后其自然返回 EOF（并发读同一管道会报错）。"""
        proc = task.process
        if proc is None or proc.pid != task.process_pid:
            return
        if proc.returncode is not None:
            return
        try:
            p = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(proc.pid),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(p.wait(), timeout=TASKKILL_TIMEOUT)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    async def cleanup_process(self, task: Task) -> None:
        """异常/取消路径统一收尾：杀进程树 + 二次 wait 兜底 + 释放引用"""
        await self.kill_tree(task)
        proc = task.process
        if proc is not None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=KILL_TIMEOUT)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except Exception:
                    pass
            except Exception:
                pass
        task.process = None

    async def _worker_loop(self) -> None:
        while True:
            task = await self.queue.get()
            if task.is_cancelled():
                continue
            self.running = task
            try:
                await self._execute(task)
            except Exception as e:
                task.status = STATUS_FAILED
                task.result = f"[内部错误] {e}"
                task.end_time = time.time()
                await task.notify()
            finally:
                task.process = None
                task.on_update = None
                self.running = None

    async def _execute(self, task: Task) -> None:
        task.status = STATUS_RUNNING
        task.start_time = time.time()
        await task.notify()

        cmd = [task.opencode_cmd, "run", "--format", "json"]
        if task.model:
            cmd += ["-m", task.model]
        if task.session_id:
            cmd += ["-s", task.session_id]
        cmd.append(task.prompt)

        if task.is_cancelled():
            task.status = STATUS_CANCELLED
            task.result = "[已取消] 任务在启动前被取消。"
            task.end_time = time.time()
            await task.notify()
            return

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=task.workdir or None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as e:
            task.status = STATUS_FAILED
            task.result = f"[内部错误] 进程启动失败: {e}"
            task.end_time = time.time()
            await task.notify()
            return
        task.process = proc
        task.process_pid = proc.pid

        if task.is_cancelled():
            await self.cleanup_process(task)
            task.status = STATUS_CANCELLED
            task.result = "[已取消] 任务已终止。"
            task.end_time = time.time()
            await task.notify()
            return

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=task.timeout
            )
        except asyncio.TimeoutError:
            await self.cleanup_process(task)
            task.status = STATUS_FAILED
            task.result = "[超时] opencode 执行超过 {} 秒，已终止".format(task.timeout)
            task.end_time = time.time()
            await task.notify()
            return
        except Exception as e:
            await self.cleanup_process(task)
            task.status = STATUS_FAILED
            task.result = f"[内部错误] {e}"
            task.end_time = time.time()
            await task.notify()
            return

        if task.is_cancelled():
            task.status = STATUS_CANCELLED
            task.result = "[已取消] 任务已终止。"
            task.end_time = time.time()
            await task.notify()
            return

        out_text = stdout.decode("utf-8", errors="replace")
        err_text = stderr.decode("utf-8", errors="replace").strip()

        new_session = None
        texts = []
        for line in out_text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                evt = json.loads(line)
            except Exception:
                continue
            if evt.get("sessionID"):
                new_session = evt["sessionID"]
            if evt.get("type") == "text" and isinstance(evt.get("part"), dict):
                t = evt["part"].get("text")
                if t:
                    texts.append(t)

        task.new_session = new_session
        if texts:
            task.result = "\n".join(texts).strip()
            task.status = STATUS_COMPLETED
        elif proc.returncode != 0:
            task.status = STATUS_FAILED
            task.result = "[执行失败] 退出码 {}\n{}".format(
                proc.returncode, err_text[-1500:]
            )
        else:
            task.status = STATUS_COMPLETED
            task.result = "[无输出]"
        task.end_time = time.time()
        await task.notify()
