"""
流式 TTS 流水线测试

运行：python3 -m unittest tests.test_tts_pipeline -v
"""
import os
import random
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest

# 使用仓库自带的默认配置，避免读取（或交互式创建）~/.wukong/config.yml
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONFIG_DIR = tempfile.mkdtemp(prefix="wukong-test-")
shutil.copy(os.path.join(_ROOT, "static", "default.yml"), os.path.join(_CONFIG_DIR, "config.yml"))
os.environ["WUKONG_CONFIG"] = _CONFIG_DIR

# snowboy 依赖 pyaudio 等原生库，测试中用空模块替代
for _name in ["snowboy", "snowboy.snowboydecoder"]:
    sys.modules.setdefault(_name, types.ModuleType(_name))
sys.modules["snowboy"].snowboydecoder = sys.modules["snowboy.snowboydecoder"]

from robot import constants, utils
from robot.Conversation import Conversation
from robot.TTSPipeline import SpeechSession, TextSegmenter, clean_for_tts


class FakeTTS:
    def __init__(self, min_delay=0.02, max_delay=0.2, tmpdir=None):
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.tmpdir = tmpdir or tempfile.mkdtemp()
        self.calls = []
        self.lock = threading.Lock()

    def get_speech(self, text):
        with self.lock:
            self.calls.append(text)
        time.sleep(random.uniform(self.min_delay, self.max_delay))
        fd, path = tempfile.mkstemp(suffix=".mp3", dir=self.tmpdir)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        return path


class FakePlayer:
    """按入队顺序“播放”，每条耗时 play_time 秒，播完回调 onCompleted"""

    def __init__(self, play_time=0.03):
        self.play_time = play_time
        self.played = []  # [(text, delete)]
        self.enqueue_times = []
        self.queue = []
        self.cond = threading.Condition()
        self.stopped = False
        threading.Thread(target=self._loop, daemon=True).start()

    def play(self, src, delete=False, onCompleted=None):
        with self.cond:
            self.enqueue_times.append(time.time())
            self.queue.append((src, delete, onCompleted))
            self.cond.notify_all()

    def _loop(self):
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.queue)
                src, delete, onCompleted = self.queue.pop(0)
            with open(src, encoding="utf-8") as f:
                self.played.append((f.read(), delete))
            time.sleep(self.play_time)
            if delete and os.path.exists(src):
                os.remove(src)
            onCompleted and onCompleted()

    def stop(self):
        with self.cond:
            self.queue.clear()

    def is_playing(self):
        return bool(self.queue)

    def texts(self):
        return [t for t, _ in self.played]


def make_conversation(tts, player):
    """绕过 __init__（会加载 ASR/TTS/插件），只装配朗读相关的成员"""
    conv = Conversation.__new__(Conversation)
    conv.tts = tts
    conv.player = player
    conv.brain = None
    conv.immersiveMode = None
    conv.onSay = None
    conv.onStream = None
    conv.history = types.SimpleNamespace(add_message=lambda m: None)
    conv.lifeCycleHandler = types.SimpleNamespace(onResponse=lambda t, text: None)
    conv.tts_lock = threading.RLock()
    conv._speech_sessions = set()
    conv._speech_sessions_lock = threading.Lock()
    return conv


def wait_until(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class TextSegmenterTest(unittest.TestCase):
    def test_first_segment_short_then_merge(self):
        seg = TextSegmenter(first_min=6, min_len=20, max_len=80)
        out = seg.feed("你好，我是悟空。今天天气不错，适合出门走走，记得带伞哦！") + seg.flush()
        self.assertEqual(out, ["你好，我是悟空。", "今天天气不错，适合出门走走，记得带伞哦！"])

    def test_first_segment_cut_at_comma(self):
        seg = TextSegmenter(first_min=6, min_len=20, max_len=80)
        out = seg.feed("好的没问题，我这就帮你查一下明天的天气")
        self.assertEqual(out, ["好的没问题，"])
        self.assertEqual(seg.flush(), ["我这就帮你查一下明天的天气"])

    def test_token_by_token_equals_whole(self):
        text = "第一句话。第二句话比较长，需要合并在一起才自然，对吧？最后一句"
        a = TextSegmenter()
        whole = a.feed(text) + a.flush()
        b = TextSegmenter()
        stream = []
        for ch in text:
            stream += b.feed(ch)
        stream += b.flush()
        self.assertEqual(whole, stream)

    def test_decimal_and_url_not_split(self):
        seg = TextSegmenter(first_min=2, min_len=2, max_len=80)
        out = seg.feed("圆周率约3.14。详见https://a.com/x.html，谢谢。") + seg.flush()
        self.assertEqual(out, ["圆周率约3.14。", "详见https://a.com/x.html，", "谢谢。"])
        self.assertEqual(clean_for_tts(out[1]), "详见，")

    def test_drop_punctuation_only(self):
        seg = TextSegmenter()
        self.assertEqual(seg.feed("。\n！") + seg.flush(), [])

    def test_feed_until_code_fence(self):
        seg = TextSegmenter(first_min=2)
        segments, hit = seg.feed_until("示例如下：``", "```")
        self.assertFalse(hit)
        segments2, hit = seg.feed_until("`python\nprint(1)", "```")
        self.assertTrue(hit)
        self.assertEqual(segments + segments2, ["示例如下："])

    def test_clean_for_tts(self):
        self.assertEqual(clean_for_tts("**重点**：看这里"), "重点：看这里")
        self.assertEqual(clean_for_tts("- 第一项"), "第一项")
        self.assertEqual(clean_for_tts("https://a.com"), "")


class SpeechSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_order_preserved_and_completed_once(self):
        tts = FakeTTS(0.01, 0.15, self.tmpdir)
        player = FakePlayer()
        fired = []
        session = SpeechSession(tts, player, onCompleted=lambda: fired.append(time.time()))
        texts = [f"第{i}句" for i in range(10)]
        for t in texts:
            session.submit(t)
        session.close()
        audios = session.wait(timeout=5)
        self.assertEqual(len(audios), 10)
        self.assertTrue(wait_until(lambda: fired))
        time.sleep(0.1)
        self.assertEqual(player.texts(), texts)
        self.assertEqual(len(fired), 1)
        # 临时文件播完即删
        self.assertEqual(os.listdir(self.tmpdir), [])

    def test_failed_segment_skipped(self):
        tts = FakeTTS(0.01, 0.03, self.tmpdir)
        original = tts.get_speech

        def flaky(text):
            if text == "坏的":
                raise RuntimeError("tts error")
            return original(text)

        tts.get_speech = flaky
        player = FakePlayer()
        fired = []
        session = SpeechSession(tts, player, onCompleted=lambda: fired.append(1))
        for t in ["一", "坏的", "三"]:
            session.submit(t)
        session.close()
        session.wait(timeout=5)
        self.assertTrue(wait_until(lambda: fired))
        self.assertEqual(player.texts(), ["一", "三"])

    def test_empty_session_fires_completed(self):
        fired = []
        session = SpeechSession(FakeTTS(), FakePlayer(), onCompleted=lambda: fired.append(1))
        session.submit("https://only.url")
        session.close()
        self.assertEqual(session.wait(timeout=1), [])
        self.assertEqual(fired, [1])

    def test_cache_written_and_hit(self):
        old_temp = constants.TEMP_PATH
        constants.TEMP_PATH = self.tmpdir
        try:
            tts = FakeTTS(0.01, 0.02, tempfile.mkdtemp())
            player = FakePlayer()
            for _ in range(2):
                s = SpeechSession(tts, player, cache=True)
                s.submit("抱歉，刚刚没听清")
                s.close()
                s.wait(timeout=5)
            self.assertTrue(wait_until(lambda: len(player.played) == 2))
            self.assertEqual(tts.calls, ["抱歉，刚刚没听清"])  # 第二次命中缓存
            self.assertTrue(all(delete is False for _, delete in player.played))
            self.assertIsNotNone(utils.getCache("抱歉，刚刚没听清"))
        finally:
            constants.TEMP_PATH = old_temp


class ConversationStreamTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self._lru = utils.lruCache
        utils.lruCache = lambda: None

    def tearDown(self):
        utils.lruCache = self._lru
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @staticmethod
    def token_stream(text, interval):
        def gen():
            for ch in text:
                time.sleep(interval)
                yield ch

        return gen

    def test_stream_not_blocked_by_tts(self):
        """TTS 每段 0.3s，LLM 输出不应被合成拖慢"""
        tts = FakeTTS(0.3, 0.3, self.tmpdir)
        player = FakePlayer()
        conv = make_conversation(tts, player)
        text = "好的，我来介绍一下。悟空是一个开源的语音对话机器人。它支持多种语音识别引擎。也支持很多大模型。"
        consumed = []
        conv.onStream = lambda data, uuid: consumed.append(time.time())
        fired = []
        start = time.time()
        conv.stream_say(self.token_stream(text, 0.005), onCompleted=lambda: fired.append(1))
        stream_time = consumed[-1] - start
        first_audio = player.enqueue_times[0] - start
        segments = len(tts.calls)
        self.assertGreaterEqual(segments, 4)
        # 旧实现读流时间 ≈ 段数 × 0.3s；新实现只取决于 token 速度
        self.assertLess(stream_time, 0.3 * 2)
        self.assertLess(first_audio, 0.5)
        self.assertTrue(wait_until(lambda: fired))
        self.assertEqual("".join(player.texts()), text)

    def test_interrupt_stops_stream_and_playback(self):
        tts = FakeTTS(0.05, 0.05, self.tmpdir)
        player = FakePlayer(play_time=0.2)
        conv = make_conversation(tts, player)
        text = "第一句话。" * 30
        fired = []
        consumed = []
        conv.onStream = lambda data, uuid: consumed.append(data)
        t = threading.Thread(
            target=conv.stream_say,
            args=(self.token_stream(text, 0.01),),
            kwargs={"onCompleted": lambda: fired.append(1)},
        )
        t.start()
        self.assertTrue(wait_until(lambda: player.played))
        conv.interrupt()
        t.join(timeout=2)
        self.assertFalse(t.is_alive(), "打断后 stream_say 应尽快返回")
        self.assertLess(len(consumed), len(text), "打断后应停止读取 LLM 流")
        time.sleep(0.3)
        self.assertLess(len(player.played), 5)
        self.assertEqual(fired, [], "被打断的朗读不应触发完成回调")

    def test_code_block_skipped(self):
        tts = FakeTTS(0.01, 0.02, self.tmpdir)
        player = FakePlayer()
        conv = make_conversation(tts, player)
        conv.stream_say(self.token_stream("示例如下：\n```python\nprint(1)\n```\n结束。", 0))
        self.assertTrue(wait_until(lambda: len(player.played) == 2))
        self.assertEqual(player.texts(), ["示例如下：", "内容包含代码，我就不念了"])

    def test_say_splits_and_plays_in_order(self):
        tts = FakeTTS(0.01, 0.1, self.tmpdir)
        player = FakePlayer()
        conv = make_conversation(tts, player)
        conv.say("现在是北京时间，下午三点整。今天是星期三！明天会下雨吗？会的")
        self.assertTrue(wait_until(lambda: len(player.played) == 5))
        self.assertEqual(
            player.texts(),
            ["现在是北京时间，", "下午三点整。", "今天是星期三！", "明天会下雨吗？", "会的"],
        )


if __name__ == "__main__":
    unittest.main()
