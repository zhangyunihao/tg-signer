"""消息中心：同账号 + 同频道的「发言数未达标」提醒合并后一次点击即可全部已读。"""

from datetime import datetime, timedelta

from tg_signer.webui import giveaway
from tg_signer.webui.messages import (
    collect_messages,
    is_message_unread,
    load_read_keys,
    message_html,
    message_keys,
    save_read_keys,
)


def _speech_alert(title, required, time_str=None):
    # 默认用当前时间：提醒超过兜底有效期（30 天）会被消息中心过滤
    return {
        "account": "alice",
        "bot": "giveaway_bot",
        "group": "上海艺术展览会交流群",
        "title": title,
        "required": required,
        "time": time_str or datetime.now().strftime("%m-%d %H:%M:%S"),
    }


def _speech_messages(tmp_path):
    return [m for m in collect_messages(tmp_path) if m["tag"] == "发言数未达标"]


def test_speech_alerts_merge_and_read_at_once(tmp_path):
    giveaway.save_speech_alerts(
        tmp_path,
        [
            _speech_alert("抽奖A", 3),
            _speech_alert("抽奖B", 5),
        ],
    )

    msgs = _speech_messages(tmp_path)
    assert len(msgs) == 1
    merged = msgs[0]
    assert len(message_keys(merged)) == 2
    assert "抽奖B" in merged["text"]

    read_keys = set()
    assert is_message_unread(merged, read_keys)
    # 模拟点击合并消息：一次把合并里的全部原始提醒标为已读
    read_keys.update(message_keys(merged))
    assert not is_message_unread(merged, read_keys)
    # 全部已读后仍保持合并为一条，不炸开成多条已读消息
    assert len(_speech_messages(tmp_path)) == 1


def test_speech_alerts_in_different_groups_stay_separate(tmp_path):
    giveaway.save_speech_alerts(
        tmp_path,
        [
            _speech_alert("抽奖A", 3),
            {
                **_speech_alert("抽奖B", 5),
                "group": "另一个群",
            },
        ],
    )

    msgs = _speech_messages(tmp_path)
    assert len(msgs) == 2
    assert all(len(message_keys(m)) == 1 for m in msgs)


def test_speech_alert_expired_by_draw_time_hidden(tmp_path):
    """抽奖开奖时间已过：该条发言提醒不再出现在消息中心。"""
    giveaway.save_speech_alerts(
        tmp_path,
        [
            {
                **_speech_alert("上海茶百道双11抽奖活动", 99),
                "expire": "2020-11-11T20:00:00",
            },
            _speech_alert("仍在进行中的抽奖", 5),
        ],
    )

    msgs = _speech_messages(tmp_path)
    assert len(msgs) == 1
    assert "仍在进行中的抽奖" in msgs[0]["text"]
    assert "茶百道" not in msgs[0]["text"]


def test_speech_alert_older_than_ttl_hidden(tmp_path):
    """没有开奖时间的旧提醒：超过兜底有效期后不再提示（抽奖早已结束）。"""
    old = (datetime.now() - timedelta(days=40)).strftime("%m-%d %H:%M:%S")
    giveaway.save_speech_alerts(tmp_path, [_speech_alert("旧抽奖", 10, old)])

    assert _speech_messages(tmp_path) == []


def test_giveaway_ended_event_clears_matching_speech_alert(tmp_path):
    """已结束/已开奖事件按账号 + 标题清掉对应提醒，不影响其他抽奖。"""
    giveaway.save_speech_alerts(
        tmp_path,
        [
            {
                **_speech_alert("上海茶百道双11抽奖活动", 99),
                "match": "🎰 上海茶百道双11抽奖活动 …",
            },
            {**_speech_alert("仍在进行的抽奖", 5), "match": "🎰 仍在进行的抽奖 …"},
        ],
    )

    giveaway.handle_giveaway_event(
        None,
        tmp_path,
        {
            "type": "giveaway_ended",
            "account": "alice",
            "title": "上海茶百道双11抽奖活动",
            "match": "🎰 上海茶百道双11抽奖活动 …",
        },
    )

    assert [a["title"] for a in giveaway.load_speech_alerts(tmp_path)] == [
        "仍在进行的抽奖"
    ]
    (msg,) = _speech_messages(tmp_path)
    assert "茶百道" not in msg["text"]


def test_giveaway_ended_matches_legacy_alert_by_title(tmp_path):
    """旧提醒没有 match 字段：按展示标题（标题行）清理。"""
    giveaway.save_speech_alerts(tmp_path, [_speech_alert("上海茶百道双11抽奖活动", 99)])

    giveaway.handle_giveaway_event(
        None,
        tmp_path,
        {
            "type": "giveaway_ended",
            "account": "alice",
            "title": "上海茶百道双11抽奖活动",
            "match": "🎰 上海茶百道双11抽奖活动 旧帖首段",
        },
    )

    assert giveaway.load_speech_alerts(tmp_path) == []
    assert _speech_messages(tmp_path) == []


def test_speech_required_event_keeps_draw_expiry(tmp_path):
    """speech_required 事件带的开奖时间/标题快照落到提醒里，供开奖后清理。"""
    giveaway.handle_giveaway_event(
        None,
        tmp_path,
        {
            "type": "speech_required",
            "account": "alice",
            "bot": "giveaway_bot",
            "title": "上海茶百道双11抽奖活动",
            "match": "🎰 上海茶百道双11抽奖活动 …",
            "expire": "2099-11-11T20:00:00",
            "group": "上海艺术展览会交流群",
            "required": 99,
        },
    )

    (alert,) = giveaway.load_speech_alerts(tmp_path)
    assert alert["expire"] == "2099-11-11T20:00:00"
    assert alert["match"] == "🎰 上海茶百道双11抽奖活动 …"
    assert len(_speech_messages(tmp_path)) == 1


def test_group_reference_bolded_in_message_html(tmp_path):
    """所有消息渲染 HTML 时，群组引用整体加重展示。"""
    giveaway.save_speech_alerts(tmp_path, [_speech_alert("抽奖A", 3)])

    (msg,) = _speech_messages(tmp_path)
    html = message_html(msg)
    assert "<b>群组「上海艺术展览会交流群」</b>" in html
    # 通知/推送用的纯文本正文不含任何 HTML 标记
    assert "<b>" not in msg["text"]


def test_win_prize_bolded_in_message_html(tmp_path):
    """中奖消息渲染 HTML 时，奖品行加重展示，其余正文原样保留。"""
    giveaway.save_win_alerts(
        tmp_path,
        [
            {
                "account": "alice",
                "bot": "giveaway_bot",
                "text": "💐 中奖提醒 💐\n恭喜您中奖了！\n中奖奖品：18.8\n防伪编号：H123",
                "time": "11-04 10:00:00",
            }
        ],
    )

    (msg,) = [m for m in collect_messages(tmp_path) if m["tag"] == "中奖"]
    assert '<b class="tgs-msg-prize">中奖奖品：18.8</b>' in message_html(msg)
    assert "防伪编号：H123" in msg["text"]
    assert "<b>" not in msg["text"]


def test_win_prize_bolded_when_value_on_next_line(tmp_path):
    """奖品写在「赢得了奖品:」换行后的下一行时，奖品值同样加重展示。"""
    giveaway.save_win_alerts(
        tmp_path,
        [
            {
                "account": "旭贵11",
                "bot": "Lottery8Bot",
                "text": (
                    "💐💐💐你中奖了💐💐💐\n"
                    "🤩恭喜你!旭贵onze 『叶灵儿的目录榜单回馈抽奖🎟️』"
                    "活动中您赢得了奖品: \n"
                    "🎁 ✌🏻500元优惠券\n"
                    "在此表示衷心祝贺🎉"
                ),
                "time": "11-10 14:29:21",
            }
        ],
    )

    (msg,) = [m for m in collect_messages(tmp_path) if m["tag"] == "中奖"]
    html = message_html(msg)
    assert "500元优惠券</b>" in html
    assert '<b class="tgs-msg-prize">赢得了奖品:' in html


def test_win_alert_prize_led_and_highlighted(tmp_path):
    """奖品写在长段抽奖说明之后：入库后仍保留，提醒文案把奖品提前，渲染时加重。"""
    text = (
        "💐💐💐 中奖提醒 💐💐💐\n\n"
        "🔖 防伪编号：H179620117958\n\n"
        "🎰 红包/优惠抽奖-闵行糯糯 @db197460 宠粉福利\n\n"
        "🎊 知遥 恭喜您中奖了！\n\n"
        "⚠️ 抽奖说明：\n"
        + "\n".join(f"（{i}）中奖后请按时兑奖并提交报告" for i in range(1, 16))
        + "\n\n💁 参与情况：53达标 / 66报名\n\n"
        "💰️ 获得奖品：夜减500优惠券\n🎅 联系领奖：@db197460"
    )
    assert text.index("获得奖品") > 300
    giveaway._handle_win_event(
        None,
        tmp_path,
        {"type": "win", "account": "alice", "bot": "db197460", "mid": 9, "text": text},
    )
    alert = giveaway.load_win_alerts(tmp_path)[0]
    assert "获得奖品：夜减500优惠券" in alert["text"]
    line = giveaway.format_win_alert(alert)
    # 奖品提到冒号后的最前面，只出现一次
    assert line.split("：", 1)[1].startswith("获得奖品：夜减500优惠券")
    assert line.count("获得奖品：夜减500优惠券") == 1
    (msg,) = [m for m in collect_messages(tmp_path) if m["tag"] == "中奖"]
    assert '<b class="tgs-msg-prize">获得奖品：夜减500优惠券</b>' in message_html(msg)


def test_win_prize_bolded_for_bare_prize_label(tmp_path):
    """@lotteryBa_bot 的「🎁奖品: 现金红包20*1」同样提前并加重展示。"""
    giveaway.save_win_alerts(
        tmp_path,
        [
            {
                "account": "扣扣un",
                "bot": "lotteryBa_bot",
                "text": (
                    "🎉🎉 恭喜你，中奖啦~ 🎉🎉\n"
                    "🎁奖品: 现金红包20*1\n"
                    "🤖活动链接: https://t.me/xichafuli/3057\n"
                    "📒领奖说明: 将此中奖信息截图，并发送给 @tangtang775 兑换奖品！"
                ),
                "time": "12-11 14:24:54",
            }
        ],
    )

    (msg,) = [m for m in collect_messages(tmp_path) if m["tag"] == "中奖"]
    line = msg["text"]
    assert line.split("：", 1)[1].startswith("奖品: 现金红包20*1")
    assert line.count("现金红包20*1") == 1
    assert '<b class="tgs-msg-prize">奖品: 现金红包20*1</b>' in message_html(msg)
    assert "<b>" not in line


def test_win_prize_bolded_for_prize_wei_label(tmp_path):
    """@shdaoyou_bot 的「奖品为 半价福利（限P）」同样提前并加重，且不吞后半句。"""
    giveaway.save_win_alerts(
        tmp_path,
        [
            {
                "account": "沐风dix",
                "bot": "shdaoyou_bot",
                "text": (
                    "沐风，恭喜您，参加抽奖活动「浦东婉柔 半价抽奖」中奖了，"
                    "奖品为 半价福利（限P），请联系发起人领取奖品。"
                ),
                "time": "12-10 14:59:01",
            }
        ],
    )

    (msg,) = [m for m in collect_messages(tmp_path) if m["tag"] == "中奖"]
    line = msg["text"]
    assert line.split("：", 1)[1].startswith("奖品为 半价福利（限P）")
    assert "<b>" not in line
    html = message_html(msg)
    assert '<b class="tgs-msg-prize">奖品为 半价福利（限P）</b>' in html
    # 领奖说明留在奖品高亮之外
    assert "请联系发起人领取奖品" not in html.split("tgs-msg-prize")[1].split("</b>")[0]


def test_win_alert_shows_forward_failures(tmp_path):
    """中奖提醒展示转发失败原因；旧提醒（无该字段）展示保持原样。"""
    giveaway.save_win_alerts(
        tmp_path,
        [
            {
                "account": "8",
                "bot": "LotteryBestBot",
                "text": "恭喜您中奖了",
                "time": "11-05 03:47:00",
                "fwd_failures": ["-1004324986564：CHAT_WRITE_FORBIDDEN"],
            },
            {
                "account": "alice",
                "bot": "giveaway_bot",
                "text": "恭喜您中奖了",
                "time": "11-04 10:00:00",
            },
        ],
    )

    msgs = [m for m in collect_messages(tmp_path) if m["tag"] == "中奖"]
    assert len(msgs) == 2
    texts = [m["text"] for m in msgs]
    assert any(
        "转发失败：-1004324986564：CHAT_WRITE_FORBIDDEN" in text for text in texts
    )
    # 无 fwd_failures 字段的旧提醒不出现「转发失败」
    assert any("转发失败" not in text for text in texts)


def test_win_event_records_forward_failures(tmp_path):
    """win 事件里的 fwd_failures 落盘到提醒并出现在格式化文案中。"""
    giveaway._handle_win_event(
        None,
        tmp_path,
        {
            "type": "win",
            "account": "8",
            "bot": "LotteryBestBot",
            "text": "恭喜您中奖了",
            "fwd_failures": ["-1004324986564：CHAT_WRITE_FORBIDDEN"],
        },
    )
    alerts = giveaway.load_win_alerts(tmp_path)
    assert alerts[0]["fwd_failures"] == ["-1004324986564：CHAT_WRITE_FORBIDDEN"]
    assert (
        "转发失败：-1004324986564：CHAT_WRITE_FORBIDDEN"
        in giveaway.format_win_alert(alerts[0])
    )


def test_win_event_dedups_repeated_detection(tmp_path):
    """回扫重复识别同一条中奖消息：不再插入新的未读提醒。"""
    ev = {
        "type": "win",
        "account": "alice",
        "bot": "giveaway_bot",
        "mid": 7,
        "text": "恭喜您中奖了",
    }
    giveaway._handle_win_event(None, tmp_path, ev)
    giveaway._handle_win_event(None, tmp_path, ev)
    assert len(giveaway.load_win_alerts(tmp_path)) == 1


def test_win_event_dedups_legacy_alert_without_mid(tmp_path):
    """旧提醒没有 mid：按账号 + bot + 正文识别同一消息，不重复插入未读。"""
    giveaway.save_win_alerts(
        tmp_path,
        [
            {
                "account": "alice",
                "bot": "giveaway_bot",
                "text": "恭喜您中奖了",
                "time": "11-04 10:00:00",
            }
        ],
    )
    giveaway._handle_win_event(
        None,
        tmp_path,
        {
            "type": "win",
            "account": "alice",
            "bot": "giveaway_bot",
            "mid": 7,
            "text": "恭喜您中奖了",
        },
    )
    assert len(giveaway.load_win_alerts(tmp_path)) == 1


def test_win_message_key_prefers_message_id(tmp_path):
    """新提醒用原始消息 id 做已读键，检测时间变化不再冲掉已读状态。"""
    giveaway.save_win_alerts(
        tmp_path,
        [
            {
                "account": "alice",
                "bot": "giveaway_bot",
                "mid": 42,
                "text": "恭喜您中奖了",
                "time": "11-04 10:00:00",
            },
            {
                "account": "bob",
                "bot": "giveaway_bot",
                "text": "恭喜您中奖了",
                "time": "11-04 09:00:00",
            },
        ],
    )
    keys = {m["key"] for m in collect_messages(tmp_path) if m["tag"] == "中奖"}
    assert "win|alice|giveaway_bot|42" in keys
    # 旧提醒没有 mid，保持按时间生成，历史已读状态不失效
    assert "win|bob|giveaway_bot|11-04 09:00:00" in keys


def test_read_state_keeps_win_keys_above_limit(tmp_path):
    """已读键超阈值时只清理陈旧键，不能按字母序把 win| 键成批丢掉。"""
    giveaway.save_win_alerts(
        tmp_path,
        [
            {
                "account": "alice",
                "bot": "giveaway_bot",
                "mid": 42,
                "text": "恭喜您中奖了",
                "time": "11-04 10:00:00",
            }
        ],
    )
    (msg,) = [m for m in collect_messages(tmp_path) if m["tag"] == "中奖"]
    stale = {f"speak_failed|x|y|口令|11-01 00:00:{i % 60:02d}|{i}" for i in range(1200)}
    save_read_keys(tmp_path, stale | {msg["key"]})

    keys = load_read_keys(tmp_path)
    assert msg["key"] in keys
    # 已不存在的陈旧键被清理，文件不会无限增长
    assert not (stale & keys)


def test_message_html_escapes_untrusted_text(tmp_path):
    """正文来自 bot 消息/异常信息：HTML 必须先转义，不允许注入标签。"""
    giveaway.save_speech_alerts(
        tmp_path,
        [
            {
                **_speech_alert("抽奖A", 3),
                "group": "<img src=x>",
            }
        ],
    )

    (msg,) = _speech_messages(tmp_path)
    html = message_html(msg)
    assert "<img" not in html
    assert "&lt;img src=x&gt;" in html
    assert "<b>群组「&lt;img src=x&gt;」</b>" in html
