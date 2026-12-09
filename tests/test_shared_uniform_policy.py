"""Tests for shared LAN uniform policy precedence, inheritance, and edit lock."""

from __future__ import annotations

import hashlib
from pathlib import Path
import tkinter as tk
from unittest.mock import patch

from src.engine.uniform_cup_rules import SOURCE_BACKED_UNIFORM_ITEM_SPECS
from src.services.fiscal_run import resolve_uniform_policy_path
from src.services import uniform_policy_store as store
from src.ui.uniform_policy_dialog import build_uniform_policy_editor


def _sample_table(cc_code: str = "1412000006", *, pants: bool = True) -> store.UniformPolicyTable:
    marks = {spec.key: False for spec in SOURCE_BACKED_UNIFORM_ITEM_SPECS}
    marks["pants"] = pants
    return store.UniformPolicyTable(
        rows=[store.UniformPolicyRow(cc_code=cc_code, name_jp="Test Dept", marks=marks)]
    )


def test_default_shared_policy_root_derives_sibling_of_update_folder(monkeypatch):
    monkeypatch.delenv(store.SHARED_POLICY_ENV_VAR, raising=False)
    resolved = store.default_shared_policy_root()
    assert resolved is not None
    assert Path(resolved).name == "shared_policy"
    assert Path(resolved).parent.name == "MP Saisan"


def test_resolve_uniform_policy_prioritizes_explicit_then_lan_then_local(monkeypatch, tmp_path):
    project_root = tmp_path / "project"
    shared_root = tmp_path / "lan" / "shared_policy"
    monkeypatch.setenv(store.SHARED_POLICY_ENV_VAR, str(shared_root))

    local_file = Path(store.default_uniform_policy_path(project_root, 2028))
    lan_file = Path(store.shared_uniform_policy_path(2028, shared_root=shared_root))
    explicit_file = tmp_path / "custom" / "override_FY2028.xlsx"

    assert resolve_uniform_policy_path(2028, base_dir=project_root) is None

    store.save_uniform_policy_table(local_file, _sample_table(pants=False))
    assert resolve_uniform_policy_path(2028, base_dir=project_root) == str(local_file.resolve())

    store.save_uniform_policy_table(lan_file, _sample_table(pants=True))
    assert resolve_uniform_policy_path(2028, base_dir=project_root) == str(lan_file.resolve())

    store.save_uniform_policy_table(explicit_file, _sample_table(pants=False))
    assert resolve_uniform_policy_path(2028, str(explicit_file), base_dir=project_root) == str(explicit_file.resolve())


def test_resolve_uniform_policy_falls_back_to_local_when_lan_file_invalid(monkeypatch, tmp_path):
    project_root = tmp_path / "project"
    shared_root = tmp_path / "lan" / "shared_policy"
    monkeypatch.setenv(store.SHARED_POLICY_ENV_VAR, str(shared_root))

    local_file = Path(store.default_uniform_policy_path(project_root, 2028))
    lan_file = Path(store.shared_uniform_policy_path(2028, shared_root=shared_root))
    lan_file.parent.mkdir(parents=True, exist_ok=True)
    lan_file.write_bytes(b"corrupt")
    store.save_uniform_policy_table(local_file, _sample_table())

    assert resolve_uniform_policy_path(2028, base_dir=project_root) == str(local_file.resolve())


def test_find_previous_uniform_policy_prefers_lan_over_local_same_year(tmp_path):
    project_root = tmp_path / "project"
    shared_root = tmp_path / "lan" / "shared_policy"
    local_2028 = Path(store.default_uniform_policy_path(project_root, 2028))
    lan_2028 = Path(store.shared_uniform_policy_path(2028, shared_root=shared_root))

    store.save_uniform_policy_table(local_2028, _sample_table(pants=False))
    store.save_uniform_policy_table(lan_2028, _sample_table(pants=True))

    found = store.find_previous_uniform_policy(project_root, 2029, shared_root=shared_root)
    assert found == (2028, str(lan_2028.resolve()))


def test_verify_uniform_policy_edit_password_rejects_blank_and_wrong_values(monkeypatch):
    assert not store.verify_uniform_policy_edit_password("")
    assert not store.verify_uniform_policy_edit_password("   ")
    assert not store.verify_uniform_policy_edit_password("wrong-password-123")
    assert not store.verify_uniform_policy_edit_password(None)  # type: ignore[arg-type]

    salt = "00112233445566778899aabbccddeeff"
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        b"synthetic-admin-pass",
        bytes.fromhex(salt),
        store._EDIT_PASSWORD_ITERATIONS,
    ).hex()
    monkeypatch.setattr(store, "_DEFAULT_EDIT_PASSWORD_SALT", salt)
    monkeypatch.setattr(store, "_DEFAULT_EDIT_PASSWORD_DIGEST", digest)
    assert store.verify_uniform_policy_edit_password("synthetic-admin-pass")
    assert store.verify_uniform_policy_edit_password("  synthetic-admin-pass  ")
    assert not store.verify_uniform_policy_edit_password("Synthetic-Admin-Pass")


def test_uniform_policy_editor_starts_locked_and_publishes_to_lan_when_unlocked(tmp_path):
    project_root = tmp_path / "project"
    lan_file = tmp_path / "lan" / "shared_policy" / "FY2028" / "uniform_policy_FY2028.xlsx"
    local_file = Path(store.default_uniform_policy_path(project_root, 2028))
    store.save_uniform_policy_table(local_file, _sample_table(pants=True))

    published: list[str] = []
    root = tk.Tk()
    root.withdraw()
    try:
        editor = build_uniform_policy_editor(
            root,
            fiscal_year=2028,
            project_root=project_root,
            template_path=None,
            current_policy_path=None,
            on_saved=lambda _p: None,
            shared_policy_path=lan_file,
            on_published_lan=published.append,
        )
        root.update_idletasks()

        def _find_button(widget: tk.Misc, text: str) -> tk.Widget | None:
            for child in widget.winfo_children():
                try:
                    if child.cget("text") == text:
                        return child
                except tk.TclError:
                    pass
                found = _find_button(child, text)
                if found is not None:
                    return found
            return None

        publish_btn = _find_button(editor, "Xuất lên LAN")
        assert publish_btn is not None

        with patch("src.ui.uniform_policy_dialog._prompt_edit_password", return_value=False):
            publish_btn.invoke()
        assert not lan_file.exists()
        assert published == []

        with (
            patch("src.ui.uniform_policy_dialog._prompt_edit_password", return_value=True),
            patch("src.ui.uniform_policy_dialog.messagebox.askyesno", return_value=True),
            patch("src.ui.uniform_policy_dialog.messagebox.showinfo"),
        ):
            publish_btn.invoke()

        assert lan_file.is_file()
        assert published == [str(lan_file.resolve())]
    finally:
        root.destroy()
