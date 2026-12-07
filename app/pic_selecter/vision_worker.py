"""Task-scoped local inference process; model memory disappears when it exits."""
import multiprocessing
import threading


def _serve(connection):
    from . import selection, vision
    try:
        with vision.model_session():
            while True:
                request = connection.recv()
                if request is None:
                    break
                try:
                    if isinstance(request, dict):
                        from . import local_models_v23
                        value = local_models_v23.execute(request["operation"], request["payload"])
                    else:
                        info, config, expert = request
                        value = selection._enrich_local(info, config, expert=expert)
                    connection.send((True, value))
                except Exception as exc:
                    import logging
                    logging.getLogger("pic_selecter").exception("Local vision request failed")
                    connection.send((False, (type(exc).__name__, str(exc))))
    except EOFError:
        pass
    finally:
        connection.close()


class VisionWorker:
    def __init__(self):
        context = multiprocessing.get_context("spawn")
        self.connection, child = context.Pipe()
        self.process = context.Process(target=_serve, args=(child,), name="photo-local-vision", daemon=True)
        self.lock = threading.Lock()
        self.process.start()
        child.close()

    def enrich(self, info, config, expert, cancel_check=None):
        return self._request((info, config, expert), cancel_check)

    def call(self, operation, payload, cancel_check=None):
        return self._request(dict(operation=operation, payload=payload), cancel_check)

    def _request(self, request, cancel_check=None):
        from .vision import VisionUnavailable
        from .image_work import budget
        import time
        with self.lock, budget('local_inference', cancel_check):
            if not self.process.is_alive():
                raise VisionUnavailable("本地视觉进程已退出，已保存进度，请继续任务")
            try:
                self.connection.send(request)
                deadline = time.monotonic() + 180
                while not self.connection.poll(.2):
                    if cancel_check and cancel_check():
                        # A cancelled request must not leave an unread response in the pipe.
                        self.process.terminate()
                        from .llm_runtime import TaskStopped
                        raise TaskStopped("本地视觉任务已取消，进度已保存")
                    if time.monotonic() >= deadline:
                        self.process.terminate()
                        raise VisionUnavailable("本地视觉推理180秒未返回，已保存进度")
                success, value = self.connection.recv()
            except (EOFError, BrokenPipeError, OSError) as exc:
                raise VisionUnavailable("本地视觉进程异常退出：" + str(exc)) from exc
            if not success:
                kind, message = value
                if kind in {"OSError", "FileNotFoundError"}:
                    raise OSError(message)
                raise VisionUnavailable(kind + ": " + message)
            return value

    def close(self):
        with self.lock:
            try:
                if self.process.is_alive():
                    self.connection.send(None)
            except (BrokenPipeError, OSError):
                pass
            self.process.join(timeout=5)
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(timeout=3)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(timeout=3)
            self.connection.close()
