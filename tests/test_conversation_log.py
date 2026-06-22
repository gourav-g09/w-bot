"""Tests for per-user conversation transcripts."""

from __future__ import annotations

from pathlib import Path

from app.services.conversation_log import ConversationLogger


def test_writes_per_phone_transcript(tmp_path: Path) -> None:
    logger = ConversationLogger(base_dir=str(tmp_path))

    logger.log_user("917027551702", "Salaried")
    logger.log_assistant("917027551702", "What's your monthly income?")

    transcript = (tmp_path / "917027551702.log").read_text(encoding="utf-8")
    assert "USER: Salaried" in transcript
    assert "ASSISTANT: What's your monthly income?" in transcript


def test_separate_file_per_number(tmp_path: Path) -> None:
    logger = ConversationLogger(base_dir=str(tmp_path))

    logger.log_user("111", "hi from A")
    logger.log_user("222", "hi from B")

    assert "hi from A" in (tmp_path / "111.log").read_text(encoding="utf-8")
    assert "hi from B" in (tmp_path / "222.log").read_text(encoding="utf-8")
    assert "hi from A" not in (tmp_path / "222.log").read_text(encoding="utf-8")
