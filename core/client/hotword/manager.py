# coding: utf-8
"""
热词管理模块

提供 HotwordManager 类用于管理热词的加载、替换和文件监视。
"""

from __future__ import annotations

from collections import deque
import threading
import time
import unicodedata
from pathlib import Path
from typing import Dict, Callable, Iterable, List, Optional, TYPE_CHECKING, Any, Tuple

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from rich.console import Console

from .hot_rule import RuleCorrector
from .hot_phoneme import PhonemeCorrector

# 尝试导入主项目的统一组件，失败则使用本地默认值（独立运行模式）
try:
    from config_client import ClientConfig
    HOT_THRESH = ClientConfig.hot_thresh
    HOT_SIMILAR = ClientConfig.hot_similar
except ImportError:
    HOT_THRESH = 0.8
    HOT_SIMILAR = 0.6

try:
    from config_client import BASE_DIR as _CONFIG_BASE_DIR
except Exception:
    _CONFIG_BASE_DIR = None

from . import logger

_CONTEXT_LOG_TAIL_BYTES = 2 * 1024 * 1024
_CONTEXT_HISTORY_LIMIT = 1200
_MODEL_OUTPUT_MARKER = "模型输出："


def extract_main_terms(hot_content: str) -> List[str]:
    """从 hot.txt 内容提取每行主词（首个字段，忽略注释、别名与黑名单）。"""
    terms: List[str] = []
    seen = set()
    for line in hot_content.splitlines():
        stripped = line.strip().lstrip("\ufeff")
        if not stripped or stripped.startswith("#"):
            continue
        hotword_part = stripped.split("~~~", 1)[0]
        parts = [part.strip() for part in hotword_part.split("|") if part.strip()]
        if not parts:
            continue
        target = parts[0]
        if target not in seen:
            seen.add(target)
            terms.append(target)
    return terms


def read_recent_model_outputs(
    log_path: Path,
    max_bytes: int = _CONTEXT_LOG_TAIL_BYTES,
    limit: int = _CONTEXT_HISTORY_LIMIT,
) -> List[str]:
    """只读尾巴日志中最近的原始模型输出，不保存任何句子。"""
    try:
        with open(log_path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            start = max(0, size - max_bytes)
            handle.seek(start)
            data = handle.read()
    except OSError:
        return []
    if not data:
        return []
    if start > 0:
        newline = data.find(b"\n")
        if newline < 0:
            return []
        data = data[newline + 1:]
    text = data.decode("utf-8", errors="replace")
    outputs: deque = deque(maxlen=limit)
    for line in text.splitlines():
        index = line.find(_MODEL_OUTPUT_MARKER)
        if index < 0:
            continue
        raw = line[index + len(_MODEL_OUTPUT_MARKER):].strip()
        if raw:
            outputs.append(raw)
    return list(outputs)


try:
    from core.client.state import console
except ImportError:
    try:
        from rich.console import Console
        console = Console(highlight=False)
    except ImportError:
        class MockConsole:
            def print(self, *args, **kwargs): 
                # rich 格式清洗略去，直接打印内容
                msg = str(args[0]) if args else ""
                print(msg.replace('[cyan]', '').replace('[/]', '').replace('[green4]', ''))
            def line(self): print()
        console = MockConsole()



class HotwordManager:
    """热词管理器：负责资源协调、热词文件加载与动态监控"""

    def __init__(self,
                 hotword_files: Optional[Dict[str, Path]] = None,
                 threshold: float = 0.7,
                 similar_threshold: Optional[float] = None):
        """
        初始化
        Args:
            hotword_files: 文件映射 {'hot': Path, 'rule': Path}
            threshold: 纠错阈值
            similar_threshold: 相似度阈值
        """
        self.files = hotword_files or {
            'hot': Path('hot.txt'),
            'rule': Path('hot-rule.txt'),
        }

        self.threshold = threshold
        self.similar_threshold = similar_threshold

        # 初始化各个组件
        self.phoneme_corrector = PhonemeCorrector(threshold=threshold, similar_threshold=similar_threshold)
        self.rule_corrector = RuleCorrector()

        self._observer: Optional[Observer] = None
        self._is_watcher_started = False

        # 上下文排序器：每次热词加载/刷新重建，旧代际的后台回放不得写入新实例
        self._context_lock = threading.RLock()
        self._context_ranker: Any = None
        self._context_generation = 0
        self._history_thread: Optional[threading.Thread] = None
        self._history_stop = threading.Event()

    def _base_dir(self) -> Path:
        if _CONFIG_BASE_DIR:
            return Path(_CONFIG_BASE_DIR)
        return Path(__file__).resolve().parents[3]

    def _is_production_hot(self) -> bool:
        """只有仓库实际使用的 hot.txt 才允许回放本机服务端日志。"""
        hot_path = self.files.get("hot")
        if not hot_path:
            return False
        try:
            return Path(hot_path).resolve() == (self._base_dir() / "hot.txt").resolve()
        except Exception:
            return False

    def _get_server_log_path(self) -> Path:
        return self._base_dir() / "logs" / "server_latest.log"

    def _create_context_ranker(self, terms: Iterable[str]) -> Any:
        """延迟导入并构造上下文排序器；缺失或异常时返回 None。"""
        from .context_rank import ContextRanker
        return ContextRanker(terms)

    def _rebuild_context_ranker(self, content: str) -> None:
        with self._context_lock:
            self._context_generation += 1
            generation = self._context_generation
            self._context_ranker = None

        terms = extract_main_terms(content)
        try:
            ranker = self._create_context_ranker(terms)
        except Exception:
            logger.debug("上下文排序器不可用，沿用原有纠错链路")
            return
        if ranker is None:
            return

        with self._context_lock:
            if generation != self._context_generation:
                return
            self._context_ranker = ranker

        if not self._is_production_hot():
            return
        self._start_context_history(generation, ranker)

    def _start_context_history(self, generation: int, ranker: Any) -> None:
        self._history_stop.clear()

        def worker() -> None:
            try:
                outputs = read_recent_model_outputs(self._get_server_log_path())
            except Exception:
                return
            for raw_text in outputs:
                if self._history_stop.is_set():
                    return
                with self._context_lock:
                    if generation != self._context_generation or self._context_ranker is not ranker:
                        return
                try:
                    ranker.observe(raw_text)
                except Exception:
                    logger.debug("上下文历史回放失败，停止本轮回放")
                    return

        thread = threading.Thread(
            target=worker,
            name="hotword-context-history",
            daemon=True,
        )
        self._history_thread = thread
        thread.start()

    def get_context_ranker(self) -> Any:
        with self._context_lock:
            return self._context_ranker

    def correct_with_context(self, text: str) -> str:
        """普通热词纠错前使用上下文排序器；任何异常都回退原文本。"""
        if not text or not text.strip():
            return text
        with self._context_lock:
            ranker = self._context_ranker
        if ranker is None:
            return text
        try:
            corrected = ranker.correct(text)
        except Exception:
            logger.debug("上下文排序纠错失败，回退原文本")
            return text
        return corrected if isinstance(corrected, str) else text

    def observe_context(self, text: str) -> None:
        """把原始模型输出交给当前上下文排序器；空串与异常安全忽略。"""
        if not text or not text.strip():
            return
        with self._context_lock:
            ranker = self._context_ranker
        if ranker is None:
            return
        try:
            ranker.observe(text)
        except Exception:
            logger.debug("上下文排序观察失败")

    def _get_display_width(self, text: str) -> int:
        """计算字符串的显示宽度（考虑中文字符占2个单位）"""
        width = 0
        for char in text:
            if unicodedata.east_asian_width(char) in ('W', 'F', 'A'):
                width += 2
            else:
                width += 1
        return width

    def _format_msg(self, label: str, filename: str, count: int) -> str:
        """格式化对齐消息"""
        w = self._get_display_width(label)
        padding1 = " " * max(0, 8 - w)
        w2 = self._get_display_width(filename)
        padding2 = " " * max(0, 16 - w2)
        return f"[bold cyan]{label}{padding1}：[/][cyan]{filename}{padding2}[/] 已更新[green]{count:3d}[/]条"

    def load_all(self) -> None:
        """初次加载所有资源"""
        logger.info("正在加载热词资源...")
        self._load_hot()
        self._load_rule()
        logger.info("热词资源加载完成")

    def _read_file(self, key: str) -> str:
        """读取文件的统一辅助函数"""
        path = self.files.get(key)
        if not path: return ""
        try:
            if not path.exists():
                # 缺失则创建空文件
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# 热词文件单行一个\n", encoding='utf-8')
                return ""
            return path.read_text(encoding='utf-8')
        except Exception as e:
            logger.error(f"读取文件失败 {path}: {e}")
            return ""

    def _load_hot(self) -> None:
        content = self._read_file('hot')
        num = self.phoneme_corrector.update_hotwords(content)
        self._rebuild_context_ranker(content)
        console.print(self._format_msg("热词库", "hot.txt", num))

    def _load_rule(self) -> None:
        content = self._read_file('rule')
        num = self.rule_corrector.update_rules(content)
        console.print(self._format_msg("规则库", "hot-rule.txt", num))

    def get_phoneme_corrector(self) -> PhonemeCorrector:
        return self.phoneme_corrector

    def get_rule_corrector(self) -> RuleCorrector:
        return self.rule_corrector

    def start(self) -> None:
        """开启热词服务：加载资源并启动文件监视"""
        self.load_all()
        self.start_file_watcher()

    def stop(self) -> None:
        """关闭热词服务：停止文件监视"""
        self._history_stop.set()
        self.stop_file_watcher()

    def start_file_watcher(self) -> Any:
        """启动文件监视"""
        if self._observer: return
        
        self._observer = Observer()
        handler = _HotwordFileHandler(self)
        
        # 监视每一个文件所在的目录 (去重后监听)
        watched_dirs = {p.parent.absolute() for p in self.files.values()}
        for d in watched_dirs:
            self._observer.schedule(handler, path=str(d), recursive=False)
            
        self._observer.start()
        self._is_watcher_started = True
        logger.debug(f"已启动热词文件监视: {watched_dirs}")
        return self._observer

    def stop_file_watcher(self) -> None:
        """停止文件监视"""
        if self._is_watcher_started and self._observer:
            self._observer.stop()
            self._observer.join()
            self._is_watcher_started = False
            self._observer = None
            logger.debug("热词文件监视已停止")


class _HotwordFileHandler(FileSystemEventHandler):
    """热词文件变化处理器"""

    _debounce_delay = 0.2

    def __init__(self, manager: HotwordManager):
        super().__init__()
        self.manager = manager
        # 待重新加载的文件名集合：快速连续修改多个文件时不能互相覆盖
        self._pending = set()
        self._last_event_time = 0.0
        self._timer = None
        self._lock = threading.Lock()

        # 映射文件路径名到加载函数
        # 注意：这里直接与 manager.files 动态保持一致
        self._update_mapping()

    def _update_mapping(self):
        m = self.manager
        self._file_mapping = {
            m.files['hot'].name: m._load_hot,
            m.files['rule'].name: m._load_rule,
        }

    @staticmethod
    def _event_filename(event) -> Optional[str]:
        """提取事件对应的目标文件名；原子替换时取移动后的目标路径"""
        if getattr(event, "is_directory", False):
            return None
        if getattr(event, "event_type", None) == "moved":
            # 编辑器/系统原子保存：临时文件 -> 目标文件
            path = getattr(event, "dest_path", None) or event.src_path
        else:
            path = getattr(event, "src_path", None)
        if not path:
            return None
        return Path(path).name

    def _on_change(self, event):
        filename = self._event_filename(event)
        if filename is None or filename not in self._file_mapping:
            return

        logger.debug(f"[watchdog] 热词文件变化: {filename}")
        with self._lock:
            self._pending.add(filename)
            self._last_event_time = time.time()
            if self._timer is None or not self._timer.is_alive():
                self._timer = threading.Thread(target=self._debounced_worker, daemon=True)
                self._timer.start()

    def on_modified(self, event):
        """文件修改时触发"""
        self._on_change(event)

    def on_created(self, event):
        """文件新建（含删除后重建、原子保存）时触发"""
        self._on_change(event)

    def on_moved(self, event):
        """原子替换（rename/replace 覆盖目标文件）时触发"""
        self._on_change(event)

    def _debounced_worker(self):
        """防抖工作线程：合并短时间内的多个文件事件并逐个重载"""
        while True:
            time.sleep(self._debounce_delay)

            with self._lock:
                if not self._pending:
                    # 在与 on_modified 相同的锁内清空线程引用并退出，避免新事件被丢失
                    self._timer = None
                    return
                if time.time() - self._last_event_time < self._debounce_delay:
                    continue
                filenames = list(self._pending)
                self._pending.clear()

            # 执行加载（锁外执行，期间新事件会进入下一轮）
            for filename in filenames:
                handler = self._file_mapping.get(filename)
                if not handler:
                    continue
                try:
                    handler()
                    logger.info(f"热词文件已自动重新加载: {filename}")
                except Exception as e:
                    console.print(f'热词自动更新失败：{e}', style='bright_red')
                    logger.error(f"更新热词失败: {e}", exc_info=True)


