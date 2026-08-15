"""腾讯会议转写 JSON 解析测试 (mb_core.ingest.upload)。"""

from __future__ import annotations

import json

from mb_core.ingest.upload import UploadAdapter, parse_json
from mb_shared.ids import make_meeting_id


_TENCENT_JSON = {
    "meetingInfo": {"subject": "终审"},
    "transcript": [
        {"timestamp": "19:55:05", "speaker": "林晓涵", "content": "学姐来了。"},
        {"timestamp": "19:55:20", "speaker": "赵学姐", "content": "大家好。"},
        {"type": "note", "content": "以下为完整Pitch转写"},
        {"timestamp": "19:56:00", "speaker": "陈思雨", "content": "开始Pitch。"},
    ],
    "minutes": {"summary": "..."},
    "resolutions": ["..."],
    "todos": [{"assignee": "A", "task": "x", "deadline": "7/30"}],
}


def test_parse_json_tencent_transcript() -> None:
    """腾讯会议 transcript[] → utterances: content→text, timestamp→start_ms 归零, note 跳过。"""
    text = json.dumps(_TENCENT_JSON, ensure_ascii=False)
    mid = make_meeting_id(text)
    utts = parse_json(text, mid)

    assert len(utts) == 3  # note 条目被跳过
    assert [u.speaker.display_name for u in utts] == ["林晓涵", "赵学姐", "陈思雨"]
    assert [u.text for u in utts] == ["学姐来了。", "大家好。", "开始Pitch。"]
    # timestamp 相对第一条归零: 19:55:05 → 0, +15s → 15000, +55s → 55000
    assert [u.start_ms for u in utts] == [0, 15_000, 55_000]
    # 腾讯会议无 end_ms
    assert all(u.end_ms is None for u in utts)


def test_upload_adapter_accepts_tencent_json() -> None:
    """UploadAdapter.fetch() 端到端: 腾讯会议 JSON 被判为 json 且解析出 utterances。"""
    text = json.dumps(_TENCENT_JSON, ensure_ascii=False)
    rt = UploadAdapter(raw_text=text).fetch()

    assert rt.source.platform == "upload"
    assert len(rt.utterances) == 3
    assert rt.utterances[0].speaker.display_name == "林晓涵"


def test_parse_json_utterances_contract_unchanged() -> None:
    """原有形式 A (顶层 utterances 数组) 仍正常工作 (回归保护)。"""
    text = json.dumps({"utterances": [{"speaker": "Alice", "text": "hi"}]})
    mid = make_meeting_id(text)
    utts = parse_json(text, mid)

    assert len(utts) == 1
    assert utts[0].speaker.display_name == "Alice"
    assert utts[0].text == "hi"
