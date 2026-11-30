"""Review CQ strings must use the same control/text interpretation as runtime."""
import json
from pathlib import Path

from review.loader import MohobotData


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(x) + "\n" for x in rows), encoding="utf-8")


def test_cq_group_prompt_matches_array_and_recovers_late_echo(tmp_path: Path):
    for legacy in (False, True):
        for control in ("at", "reply"):
            outputs = []
            for string in (False, True):
                root = tmp_path / f"{legacy}-{control}-{string}"
                config = root / "bots/bot_001/config.json"
                config.parent.mkdir(parents=True)
                config.write_text(json.dumps({"qq": 111}), encoding="utf-8")
                path = root / "history" / ("bot_001/group" if legacy else "group") / "42.jsonl"
                sk = "bot_001/group/42" if legacy else "_merged/group/42"
                data_key, value = ("qq", "111") if control == "at" else ("id", "bot-message")
                message = ([{"type": control, "data": {data_key: value}},
                            {"type": "text", "data": {"text": "hello & [literal]"}}])
                if string:
                    message = f"[CQ:{control},{data_key}={value}]hello &amp; &#91;literal&#93;"
                user = {"post_type": "message", "message_type": "group", "group_id": 42,
                        "self_id": 111, "user_id": 123, "message_id": "user-message",
                        "time": 1, "message": message}
                sent = {"post_type": "message_sent", "message_type": "group", "group_id": 42,
                        "self_id": 111, "bot_id": "bot_001", "message_id": "bot-message",
                        "time": 2, "source": "auto", "message": "command reply"}
                _write(path, [user])
                cache = root / "sidecar.json"
                data = MohobotData(root, cache_path=cache)
                data.load_entries(sk)
                data.flush_cache()
                data = MohobotData(root, cache_path=cache)
                original = path.read_bytes()
                with path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(sent) + "\n")
                rows = data.load_entries(sk)
                outputs.append([(row["mid"], row["text"], row["bot"]) for row in rows])
                assert path.read_bytes().startswith(original)
                data.flush_cache()
                assert MohobotData(root, cache_path=cache).load_entries(sk) == rows
            assert outputs[0] == outputs[1] == [("user-message", "hello & [literal]", "bot_001")]


def test_escaped_cq_text_does_not_become_a_control_segment(tmp_path: Path):
    path = tmp_path / "history/group/42.jsonl"
    _write(path, [
        {"post_type": "message_sent", "bot_id": "bot_001", "self_id": 111,
         "message_id": "b", "time": 1, "source": "auto", "message": "hi"},
        {"post_type": "message", "self_id": 111, "user_id": 123,
         "message_id": "u", "time": 2, "message": "&#91;CQ:at,qq=111&#93;hello"},
    ])
    assert MohobotData(tmp_path).load_entries("_merged/group/42") == []
