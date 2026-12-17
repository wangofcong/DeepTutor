"""M2-4: ``WereadCapability`` system_block / runtime_snapshot / pre_loop_seed.

Run: `.venv/bin/python -I tests/weread/test_weread_capability.py`.
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/home/wc/project/DeepTutor")

import pytest

from deeptutor.weread.account_store import WereadAccountStore, now

# The real constructor, stashed once per process (whichever weread test module
# imports first). The per-test patch below restores it after each test, so the
# modules in `tests/weread/` never chain each other's temp DBs.
if not hasattr(WereadAccountStore, "_pristine_init"):
    WereadAccountStore._pristine_init = WereadAccountStore.__init__
_PRISTINE_INIT = WereadAccountStore._pristine_init


@pytest.fixture(autouse=True)
def _isolate_store(tmp_path):
    """Point ``WereadAccountStore`` at a fresh temp DB for this test, then
    restore the pristine constructor so nothing leaks to other tests."""
    db_path = tmp_path / "weread.sqlite3"
    WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
        self, db_path=db_path
    )
    yield
    WereadAccountStore.__init__ = _PRISTINE_INIT


from deeptutor.multi_user.context import set_current_user, reset_current_user  # noqa: E402
from deeptutor.multi_user.models import CurrentUser, UserScope  # noqa: E402
from deeptutor.core.context import UnifiedContext  # noqa: E402
from deeptutor.capabilities.weread.capability import (  # noqa: E402
    SELECTION_IDS_KEY,
    WereadCapability,
)

ACCOUNT = "u_cap"
BOOK = "abc123456789012345678901"
SCOPE = UserScope(kind="user", user_id=ACCOUNT, root=Path("/tmp/weread_cap"))
USER = CurrentUser(id=ACCOUNT, username="c", role="user", scope=SCOPE)


def _seed():
    store = WereadAccountStore()
    store.upsert_account(
        ACCOUNT, {"display_name": "C", "status": "bound", "session_mode": "http_session"}
    )
    store.upsert_book(
        ACCOUNT,
        {
            "web_book_id": BOOK,
            "api_book_id": "9999",
            "title": "The Design Book",
            "web_url": f"https://weread.qq.com/web/reader/{BOOK}",
            "synced_at": now(),
        },
    )
    store.upsert_selection(
        {
            "selection_id": "sel_1",
            "account_id": ACCOUNT,
            "book_id": BOOK,
            "chapter_id": "c1",
            "chapter_title": "Ch1",
            "quote": "Simplicity is the ultimate sophistication.",
            "quote_hash": "fe3289e3429fdde7",
            "note": "Da Vinci",
            "source": "clipboard",
            "source_url": "",
            "note_id": "",
            "locator": "",
            "range": "",
            "color": "",
            "created_at": now(),
            "updated_at": now(),
        }
    )


def test_capability():
    _seed()
    tok = set_current_user(USER)
    try:
        cap = WereadCapability()
        ctx = UnifiedContext(metadata={SELECTION_IDS_KEY: ["sel_1"]})

        sb = cap.system_block(ctx, language="zh", prompts={})
        assert sb is not None and sb.content
        assert "微信读书伴学" in sb.content
        sb_en = cap.system_block(ctx, language="en", prompts={})
        assert "WeRead Companion" in sb_en.content

        rs = cap.runtime_snapshot(ctx, language="zh", prompts={})
        assert rs is not None and "正在使用微信读书伴学" in rs.content
        rs_en = cap.runtime_snapshot(ctx, language="en", prompts={})
        assert "WeRead companion active" in rs_en.content

        seed = cap.pre_loop_seed(ctx)
        assert "The Design Book" in seed
        assert "Simplicity is the ultimate sophistication." in seed
        assert "untrusted" in seed
        assert len(seed) <= 6000 + 200

        # Prompt override wins when a prompt pack supplies it.
        sb_override = cap.system_block(
            ctx, language="en", prompts={"weread": {"system": "OVERRIDE CONTENT"}}
        )
        assert sb_override.content == "OVERRIDE CONTENT"

        # Inactive with no weread context.
        assert cap.is_active(UnifiedContext(metadata={})) is False
        assert cap.system_block(UnifiedContext(metadata={}), language="en", prompts={}) is None
    finally:
        reset_current_user(tok)


def test_augment_kwargs_preserves_tool_args() -> None:
    """Tool arguments must survive the capability hook (regression: deleting
    ``kwargs`` before returning raised UnboundLocalError on every tool call)."""
    cap = WereadCapability()
    ctx = UnifiedContext(metadata={})
    args = {"query": "邓小平", "book_id": BOOK, "limit": 5}
    out = cap.augment_kwargs("weread_search_notes", args, ctx)
    assert out == args


def test_config_channel_activation() -> None:
    """M2-3: a turn's ``config`` carries weread_selection_ids (the browser's
    one-click "discuss this passage" hand-off), and it seeds the quote."""
    _seed()
    tok = set_current_user(USER)
    try:
        cap = WereadCapability()
        ctx = UnifiedContext(
            config_overrides={SELECTION_IDS_KEY: ["sel_1"]}
        )
        assert cap.is_active(ctx) is True
        seed = cap.pre_loop_seed(ctx)
        assert "The Design Book" in seed
        assert "Simplicity is the ultimate sophistication." in seed
    finally:
        reset_current_user(tok)


if __name__ == "__main__":
    base = Path(tempfile.mkdtemp(prefix="weread_cap_"))
    WereadAccountStore.__init__ = lambda self, _db_path=None: _PRISTINE_INIT(
        self, db_path=base / "weread.sqlite3"
    )
    try:
        test_capability()
        test_config_channel_activation()
        test_augment_kwargs_preserves_tool_args()
        print("ALL WEREAD CAPABILITY TESTS PASS")
    finally:
        WereadAccountStore.__init__ = _PRISTINE_INIT
