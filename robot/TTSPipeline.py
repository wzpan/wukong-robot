"""
流式 TTS 流水线

- TextSegmenter：把 LLM 逐 token 输出的文本切成适合 TTS 的片段。
  第一段尽量短（尽快出声），后续片段合并到一定长度（减少请求数、语调更自然）。
- SpeechSession：一次朗读会话。片段并发合成，按序号依次交给播放器。
  生产者（读 LLM 流的线程）只负责切句和提交，不会被 TTS 合成阻塞；
  线程间用 Condition 同步，取代原先的忙等自旋。
"""
import re
import threading
from concurrent.futures import ThreadPoolExecutor

from robot import logging, utils

logger = logging.getLogger(__name__)

# 一定断句的标点
HARD_BREAKS = "。！？!?；;\n"
# 片段够长时才断句的标点
SOFT_BREAKS = "，,、：:"

# URL 只由 ASCII 可见字符组成，遇到中文或全角标点即视为结束
_URL_PATTERN = re.compile(r"https?://[\x21-\x7e]+")
_URL_TAIL_PATTERN = re.compile(r"(https?:|://)[\x21-\x7e]*$")
_MARKDOWN_PATTERN = re.compile(r"[*#`>|]+")
_LIST_MARK_PATTERN = re.compile(r"^\s*(?:[-•]|\d+[.、])\s+", re.MULTILINE)
_WORD_PATTERN = re.compile(r"\w")


def clean_for_tts(text):
    """
    清理不适合朗读的内容：URL、Markdown 标记、列表符号

    :returns: 清理后的文本；没有可读内容时返回空字符串
    """
    if not text:
        return ""
    text = _URL_PATTERN.sub("", text)
    text = _LIST_MARK_PATTERN.sub("", text)
    text = _MARKDOWN_PATTERN.sub("", text)
    text = text.strip()
    return text if _WORD_PATTERN.search(text) else ""


class TextSegmenter:
    """增量文本切分器"""

    def __init__(self, first_min=2, min_len=20, max_len=80):
        """
        :param first_min: 第一段遇到逗号等软断点时的最小长度
        :param min_len: 后续片段遇到软断点时的最小长度
        :param max_len: 没有任何标点时的强制切分长度
        """
        self.first_min = max(1, first_min)
        self.min_len = max(self.first_min, min_len)
        self.max_len = max(self.min_len, max_len)
        self.buffer = ""
        self.emitted = 0

    def feed(self, text):
        """喂入一段文本，返回已经可以朗读的片段列表"""
        segments = []
        for ch in text or "":
            self.buffer += ch
            if self._should_cut(ch):
                segment = self._take()
                if segment:
                    segments.append(segment)
        return segments

    def feed_until(self, text, marker):
        """
        喂入文本，遇到 marker（如代码块标记）时截断，marker 之前的内容全部吐出

        :returns: (片段列表, 是否遇到了 marker)
        """
        pending = self.buffer + (text or "")
        if marker not in pending:
            return self.feed(text), False
        self.buffer = ""
        segments = self.feed(pending.split(marker, 1)[0])
        return segments + self.flush(), True

    def flush(self):
        """吐出缓冲区剩余内容"""
        segment = self._take()
        return [segment] if segment else []

    def _in_url(self):
        return bool(_URL_TAIL_PATTERN.search(self.buffer))

    def _should_cut(self, ch):
        if ch in HARD_BREAKS:
            return True
        size = len(self.buffer.strip())
        if ch == ".":
            # 3.14、v1.2、网址里的点都不断句
            prev = self.buffer[-2:-1]
            return not prev.isdigit() and not self._in_url()
        if ch in SOFT_BREAKS:
            threshold = self.first_min if self.emitted == 0 else self.min_len
            return size >= threshold and not self._in_url()
        return size >= self.max_len and not self._in_url()

    def _take(self):
        segment = self.buffer.strip()
        self.buffer = ""
        if not _WORD_PATTERN.search(segment):
            return ""
        self.emitted += 1
        return segment


class SpeechSession:
    """
    一次朗读会话：并发合成、按序播放

    用法：
        session = SpeechSession(tts, player, cache=True, onCompleted=cb)
        session.submit("第一句。")
        session.submit("第二句。")
        session.close()          # 不再有新片段
        audios = session.wait()  # 等所有片段合成完并交给播放器
    """

    def __init__(self, tts, player, cache=False, onCompleted=None, workers=5):
        self.tts = tts
        self.player = player
        self.cache = cache
        self.onCompleted = onCompleted
        self.pool = ThreadPoolExecutor(
            max_workers=max(1, int(workers or 1)), thread_name_prefix="tts"
        )
        self.cond = threading.Condition()
        self.results = {}  # index -> (voice, delete)
        self.audios = []  # 按播放顺序排列的音频文件
        self.submitted = 0  # 已提交的片段数
        self.next_index = 0  # 下一个要交给播放器的片段序号
        self.last_enqueued = -1  # 最后一个交给播放器的片段序号
        self.done_upto = -1  # 已播放完成的最大片段序号
        self.closed = False
        self.cancelled = False
        self.finished = False
        self.completed_fired = False

    def submit(self, text):
        """提交一个待朗读的片段，返回是否被接受"""
        text = clean_for_tts(text)
        if not text:
            return False
        with self.cond:
            if self.cancelled or self.closed:
                return False
            index = self.submitted
            self.submitted += 1
        logger.debug(f"提交第{index}段TTS：{text}")
        self.pool.submit(self._synthesize, index, text)
        return True

    def close(self):
        """声明不会再有新的片段"""
        with self.cond:
            if self.closed:
                return
            self.closed = True
            self._drain_locked()
            fire = self._maybe_finish_locked()
        self.pool.shutdown(wait=False)
        fire and self._fire_completed()

    def cancel(self):
        """取消会话：尚未播放的片段不再播放"""
        with self.cond:
            if self.cancelled:
                return
            self.cancelled = True
            self.finished = True
            self.cond.notify_all()
        logger.info("朗读会话已取消")

    def wait(self, timeout=None):
        """等待所有片段合成完毕并交给播放器，返回按顺序排列的音频列表"""
        with self.cond:
            self.cond.wait_for(lambda: self.finished, timeout)
            return list(self.audios)

    def _get_voice(self, text):
        """返回 (音频路径, 播放后是否删除)"""
        cached = utils.getCache(text)
        if cached:
            logger.info(f"TTS 命中缓存：{text}")
            return cached, False
        voice = self.tts.get_speech(text)
        if not voice:
            return None, False
        if self.cache:
            try:
                target = utils.saveCache(voice, text)
                utils.check_and_delete(voice)
                return target, False
            except Exception as e:  # noqa: BLE001 缓存失败不影响朗读
                logger.warning(f"保存 TTS 缓存失败：{e}")
        return voice, True

    def _synthesize(self, index, text):
        voice, delete = None, False
        if not self.cancelled:
            try:
                voice, delete = self._get_voice(text)
                logger.info(f"第{index}段TTS合成完成：{text}")
            except Exception:
                logger.exception(f"第{index}段TTS合成失败")
        with self.cond:
            self.results[index] = (voice, delete)
            self._drain_locked()
            fire = self._maybe_finish_locked()
        fire and self._fire_completed()

    def _drain_locked(self):
        """把已经轮到的片段按顺序交给播放器（调用方需持有锁）"""
        while self.next_index in self.results:
            index = self.next_index
            voice, delete = self.results.pop(index)
            self.next_index += 1
            if not voice:
                continue
            if self.cancelled:
                delete and utils.check_and_delete(voice)
                continue
            self.audios.append(voice)
            self.last_enqueued = index
            self.player.play(
                voice,
                delete=delete,
                onCompleted=lambda i=index: self._on_played(i),
            )

    def _maybe_finish_locked(self):
        """所有片段都处理完后标记结束，返回是否需要立即触发 onCompleted"""
        if self.closed and not self.finished and self.next_index >= self.submitted:
            self.finished = True
            self.cond.notify_all()
            # 没有任何音频，或者全部已经播完：立即回调
            return self.last_enqueued < 0 or self.done_upto >= self.last_enqueued
        return False

    def _on_played(self, index):
        with self.cond:
            self.done_upto = max(self.done_upto, index)
            fire = (
                self.finished
                and not self.cancelled
                and index >= self.last_enqueued
            )
        fire and self._fire_completed()

    def _fire_completed(self):
        with self.cond:
            if self.completed_fired or self.cancelled:
                return
            self.completed_fired = True
        if self.onCompleted:
            try:
                self.onCompleted()
            except Exception:
                logger.exception("朗读完成回调执行失败")
