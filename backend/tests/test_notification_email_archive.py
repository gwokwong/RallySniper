"""站内邮件全文留存回归；使用临时文件和假SMTP，不操作真实通知。"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import notifications, notifier
from app.config import NotifierConfig


class EmailArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for name, value in (("NOTIFY_FILE", Path(temp.name) / "notifications.json"), ("_items", [])):
            mock = patch.object(notifications, name, value)
            mock.start()
            self.addCleanup(mock.stop)
        self.rows = [dict(code="600160", name="测试标的", price=26.75, change_pct=0,
                          volume_ratio=1.8, turnover=5., net_inflow=100000.,
                          quote_time="20261218143500", reasons=["量价条件"])]

    def test_full_body_and_table_survive_restart_without_email_channel(self):
        body = "尾盘候选\n" + "完整依据\n" * 300
        self.assertEqual(notifier.broadcast([], "尾盘候选", body, self.rows), [])
        notifications._items = None
        notice, = notifications.list_all()
        self.assertEqual(notice["email_body"], body)
        self.assertEqual(notice["email_signals"], self.rows)
        self.assertFalse(notice["read"])

    def test_existing_notice_enriched_once_across_channels_and_retry(self):
        original = notifications.add("持仓摘要", "摘要", kind="digest")
        channels = [NotifierConfig(id=str(i), enabled=True) for i in range(2)]
        with patch.object(notifier, "send_to_channel", return_value=(False, "离线测试")) as send:
            notifier.broadcast(channels, "持仓摘要", "完整正文", self.rows)
            notifier.broadcast(channels, "持仓摘要", "完整正文", self.rows)
        notice, = notifications.list_all()
        self.assertEqual(send.call_count, 4)
        self.assertEqual(notice["id"], original["id"])
        self.assertEqual(notice["kind"], "digest")
        self.assertEqual(notice["body"], "摘要")
        self.assertEqual(notice["email_body"], "完整正文")

    def test_explicit_business_link_with_different_mail_subject(self):
        original = notifications.add("站内标题", "摘要", kind="market")
        notifier.broadcast([], "邮件标题", "邮件完整正文", self.rows, notice_id=original["id"])
        notice, = notifications.list_all()
        self.assertEqual(notice["id"], original["id"])
        self.assertEqual(notice["email_body"], "邮件完整正文")

    def test_changed_content_is_new_notice_and_ids_are_unique(self):
        notifier.broadcast([], "同一标题", "先观察", self.rows)
        notifier.broadcast([], "同一标题", "已经失效", self.rows)
        items = notifications.list_all()
        self.assertEqual(len(items), 2)
        self.assertEqual(len({item["id"] for item in items}), 2)
        notifications.mark_read(items[0]["id"])
        self.assertEqual(notifications.unread_count(), 1)
        self.assertEqual(len(json.loads(notifications.NOTIFY_FILE.read_text())), 2)

    def test_table_matches_mail_and_excludes_discipline_profit(self):
        rows = [dict(strategy="操作纪律", change_pct=46.5), *self.rows]
        notifier.broadcast([], "午盘", "操作纪律正文", rows)
        notice, = notifications.list_all()
        self.assertEqual(notice["email_signals"], self.rows)
        self.assertEqual(notice["email_body"], "操作纪律正文")

    def test_archive_failure_does_not_interrupt_original_email_delivery(self):
        channel = NotifierConfig(id="test", enabled=True)
        with patch.object(notifications, "archive_email", side_effect=OSError("临时留存故障")), \
                patch.object(notifier, "send_to_channel", return_value=(True, "邮件已发送")) as send:
            result = notifier.broadcast([channel], "原标题", "原正文", self.rows)
        send.assert_called_once_with(channel, "原标题", "原正文", self.rows)
        self.assertTrue(result[0]["success"])


if __name__ == "__main__":
    unittest.main()
